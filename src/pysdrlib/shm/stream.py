"""The writer's end of a named stream: a ring (`ring.ShmWriter`) and a manifest that says what is in it

    with ShmStream("rpps.ch3", rate=250e3, freq=433.92e6, bw=200e3) as out:   # extras go to the manifest's "info"
        out.publish(x, first)          # complex64; `first` is the stream index of x[0] (later than the last: a gap)
        out.retune(freq=434.1e6)         # a new generation: readers follow it, with a freq / rate event
"""
import ctypes
import json
import os
import re
import stat
import tempfile
import threading
import time
import weakref
from typing import Optional
from pathlib import Path

from ..base.io import retry_busy
from . import ring
from . import settings
from .. import _env

FORMAT = 2                    # the manifest's "format": a reader refuses a later one
DIR_ENV = "PYSDRLIB_SHM_DIR"
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_WINDOWS = os.name == "nt"
_open_streams = weakref.WeakValueDictionary()   # manifest path -> this process's ShmStream publishing it
_open_lock = threading.RLock()


def stream_dir(directory=None) -> Path:
    """Where the manifests are: `directory`, else $PYSDRLIB_SHM_DIR, else `pysdrlib-shm` in the temporary directory"""
    return Path(directory or _env.get(DIR_ENV) or Path(tempfile.gettempdir()) / "pysdrlib-shm")


def _anothers_link(path) -> bool:
    """`path` is a symlink another user made (not ours, nor root's): they can point it elsewhere at any moment"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) and st.st_uid not in (0, os.getuid())


def trusted(directory) -> bool:
    """What is in `directory` can be believed: it is ours, and no one else can add or replace a file. (A manifest names a
    segment a reader then maps and trusts, and an air process's files say what to connect to: one a stranger planted in a
    shared temporary directory is a way to hand it one of their own making.) Always true where that can't be asked
    (Windows)"""
    if os.name != "posix":
        return True
    if _anothers_link(directory):
        return False
    try:
        st = Path(directory).stat()
    except OSError:
        return False
    return st.st_uid == os.getuid() and not st.st_mode & 0o022


def secure(directory) -> None:
    """Make `directory` if there is none (private to us), and raise PermissionError for one that isn't ours. One of ours that
    others could write to (made by an older pysdrlib) is tightened"""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "posix":
        return
    st = directory.stat()
    if st.st_uid != os.getuid() or _anothers_link(directory):
        raise PermissionError(f"{directory} belongs to another user: set {DIR_ENV}, or pass directory=, to a directory of your own")
    if st.st_mode & 0o022:
        directory.chmod(st.st_mode & ~0o022)


def alive(pid) -> bool:
    """The process `pid` is still running (True where that can't be asked)"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if _WINDOWS:
        return _alive_windows(pid)
    if os.name != "posix":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:   # someone else's, and running
        return True
    return True


def _kernel32():
    """(kernel32, how to ask the last call's error)"""
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.argtypes, k.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
    k.GetExitCodeProcess.argtypes, k.GetExitCodeProcess.restype = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL
    k.CloseHandle.argtypes, k.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    return k, ctypes.get_last_error


def _alive_windows(pid) -> bool:
    """`alive` on Windows, where `os.kill(pid, 0)` would not ask but signal"""
    QUERY_LIMITED_INFORMATION, STILL_ACTIVE, ACCESS_DENIED = 0x1000, 259, 5
    kernel32, last_error = _kernel32()
    handle = kernel32.OpenProcess(QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return last_error() == ACCESS_DENIED   # someone else's, and there; else no such process
    try:
        code = ctypes.c_ulong()
        return not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def read_manifest(path) -> Optional[dict]:
    """The manifest at `path`, or None if there is none (a stream closed), it isn't one, or it's of a later format"""
    try:
        with retry_busy(open, path, encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(m, dict) or m.get("format") != FORMAT or not isinstance(m.get("segment"), str):
        return None
    return m


def manifest_path(name, directory=None) -> Path:
    return stream_dir(directory) / f"{name}.json"


def streams(directory=None, live=True, prefix="") -> list:
    """The manifests of the streams published here, by name. live: only those whose writer is still running. prefix:
    only the streams whose name starts with it (the others' manifests aren't read)"""
    d = stream_dir(directory)
    if not trusted(d):
        return []
    try:
        files = sorted(f for f in d.iterdir() if f.suffix == ".json" and f.name.startswith(prefix))
    except OSError:
        return []
    found = []
    for f in files:
        m = read_manifest(f)
        if m is not None and (not live or alive(m.get("pid"))):
            found.append(m)
    return found


class ShmStream:
    """Publish a stream of samples under `name`, for any process on this machine to receive (`pysdrlib.open("shm@NAME")`)

    name: letters, digits, `_`, `.` and `-` (a `.` makes a namespace: "rpps.ch3"). rate, freq: the sample rate and centre
    frequency. capacity: samples the ring holds (default one second, at least `settings.ring.MIN_CAPACITY`; held to what
    `/dev/shm` has room for). directory: where the manifest goes (see `stream_dir`). Every other keyword is written to
    the manifest's "info" (JSON values: a bandwidth, a label...) for readers to show.

    Raises FileExistsError if `name` is published already (by a running process, or an open `ShmStream` of this one),
    OSError if `/dev/shm` has no room for a ring.

    The stream is the process's that made it: a forked child's `close` (or exit) leaves it published, and the child
    can't `retune` it.
    """
    def __init__(self, name: str, rate: float, freq: float, capacity: Optional[int] = None, directory=None, **info):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError(f"{name!r}: a stream name is letters, digits, '_', '.' and '-'")
        self.name = name
        self.directory = stream_dir(directory)
        secure(self.directory)
        self.path = manifest_path(name, self.directory)
        self.pid = os.getpid()
        self.writer = None
        with _open_lock:
            key = self.path.resolve()
            mine = _open_streams.get(key)
            if mine is not None and mine.writer is not None and mine.pid == self.pid:
                raise FileExistsError(f"the stream {name!r} is published already (by this process: close it first)")
            self._start(rate, freq, capacity, info)
            _open_streams[key] = self

    def _start(self, rate, freq, capacity, info):
        name = self.name
        taken = read_manifest(self.path)
        if taken is not None and taken.get("pid") != os.getpid() and alive(taken.get("pid")):
            raise FileExistsError(f"the stream {name!r} is published already (by process {taken['pid']})")
        self.gen = taken["gen"] + 1 if taken is not None and isinstance(taken.get("gen"), int) else 0
        self.rate, self.freq, self.info = float(rate), float(freq), dict(info)
        self._capacity = capacity
        self._anchor = None            # (wall time, stream index) of this generation's first sample published
        self._anchors = {}             # segment -> [wall time, index] of the last generations (a reader may still be on one)
        self.writer = self._new_ring()
        self._write_manifest()

    def _new_ring(self):
        wanted = self._capacity if self._capacity is not None else max(settings.ring.MIN_CAPACITY, int(self.rate))
        capacity = ring.fit_capacity(wanted)
        if not capacity:
            raise OSError(f"/dev/shm has no room for a ring of {settings.ring.MIN_CAPACITY} samples")
        return ring.ShmWriter(capacity, self.gen)

    @property
    def manifest(self) -> dict:
        """What readers find in the manifest"""
        wall, index = self._anchor if self._anchor else (None, None)
        return {"format": FORMAT, "name": self.name, "segment": self.writer.name, "gen": self.gen,
                "capacity": self.writer.capacity, "rate": self.rate, "freq": self.freq, "pid": self.pid,
                "wall_time": wall, "wall_index": index, "anchors": self._anchors, "info": self.info}

    def _write_manifest(self):
        """Replace the manifest at once (a reader never sees half of one)"""
        fd, tmp = tempfile.mkstemp(prefix=f".{self.name}.", suffix=".tmp", dir=self.directory)
        tmp = Path(tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.manifest, f)
            retry_busy(os.replace, tmp, self.path)   # (not Path.replace: 3.10 binds os.replace at import, out of a test's reach)
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise

    @property
    def head(self) -> int:
        """The stream index after the newest sample published"""
        return self.writer.ring.head

    def publish(self, samples, first: int, wall_time: Optional[float] = None):
        """Append complex64 `samples` whose first has stream index `first` (at or after `head`; later is a gap).
        wall_time: `time.time()` of samples[0], when the source knows it (`RxMeta.wall_time`); the first publish of a
        generation anchors the readers' timestamps there (default: now)"""
        if self.writer is None:
            raise ValueError(f"the stream {self.name!r} is closed")
        if self._anchor is None and len(samples):
            self._anchor = (float(wall_time) if wall_time is not None else time.time(), int(first))
            self._write_manifest()   # before the samples: a reader that has them finds the anchor
        self.writer.publish(samples, first)

    def retune(self, rate: Optional[float] = None, freq: Optional[float] = None, capacity: Optional[int] = None, **info):
        """The samples published from now on are at a new rate and/or frequency: a new generation, on a new ring. Readers
        drain the old one, then follow (a freq or rate event in their RxMeta). Stream indices start over with what is
        published next. `info` keywords update the manifest's "info" (None removes one)"""
        if self.writer is None:
            raise ValueError(f"the stream {self.name!r} is closed")
        if os.getpid() != self.pid:
            raise ValueError(f"the stream {self.name!r} belongs to process {self.pid}: a forked child can't retune it")
        old = self.writer
        self.gen += 1
        self.rate = float(rate) if rate is not None else self.rate
        self.freq = float(freq) if freq is not None else self.freq
        self._capacity = capacity if capacity is not None else self._capacity
        for k, v in info.items():
            if v is None:
                self.info.pop(k, None)
            else:
                self.info[k] = v
        if self._anchor is not None:   # a reader that hasn't reached this generation's samples yet needs its anchor
            self._anchors[old.name] = list(self._anchor)
            while len(self._anchors) > settings.stream.ANCHORS:
                del self._anchors[next(iter(self._anchors))]
        self._anchor = None
        self.writer = self._new_ring()
        self._write_manifest()   # first: a reader that sees the old ring closed finds the new one
        old.close_stream()
        old.destroy()

    def close(self):
        """No more samples: readers drain what is there, then their stream ends (err.Lost)"""
        if self.writer is None:
            return
        writer, self.writer = self.writer, None
        if os.getpid() != self.pid:   # a forked child letting go of its parent's stream
            writer.destroy()
            return
        writer.close_stream()
        m = read_manifest(self.path)
        if m is not None and m.get("segment") == writer.name:   # (not one a later publisher of the name wrote)
            try:
                retry_busy(self.path.unlink)
            except FileNotFoundError:
                pass
        writer.destroy()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
