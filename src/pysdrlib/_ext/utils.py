import contextlib
import contextvars
import ctypes
import ctypes.util
import hashlib
import importlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .. import _compat, _env
from . import settings

PATH_MOD = Path(__file__).parent.parent
PATH_LIB = PATH_MOD / "_ext" / "cache"
PATH_BUNDLED = PATH_MOD / "_libs"   # the libraries a wheel carries (tools/bundle.py builds them)

_NO_BUILD = contextvars.ContextVar("pysdrlib_no_build", default=False)


@contextlib.contextmanager
def no_build():
    """While inside: no vendor library is built, PYSDRLIB_BUILD=auto or not (what only reports, as `pysdrlib info`
    and the radios that didn't answer, never starts a build of minutes)"""
    token = _NO_BUILD.set(True)
    try:
        yield
    finally:
        _NO_BUILD.reset(token)


class StaleLibrary(UserWarning):
    """A cached vendor library was built from older sources than the installed pysdrlib's"""

def rmdir(path: Path):
    for file in path.iterdir():
        if file.is_dir():
            rmdir(file)
            continue
        file.unlink()
    path.rmdir()

def is_installed(lib_name):
    libc_path = ctypes.util.find_library(lib_name)
    if libc_path is None:
        return False
    return True


# ------------------------------------------------------------------ vendor libraries, found or built on the host
# A device's compiled extension leaves the vendor library's symbols undefined (it is never linked in; on Windows it
# names the DLL, which loading it first satisfies).
# `VendorLibrary.load` makes them available when the device package is first imported. A wheel carries a copy
# (bundled), tried in this order:
#
#     1. a copy the user built from the vendored sources since (`pysdrlib build <driver> --force`)
#     2. the bundled one
#     3. the system library
#
# PYSDRLIB_SYSTEM_LIBS puts the system library first ("1" or "all", or names: "uhd,hackrf"). Without a bundled copy (an
# install from source):
#
#     1. the system library, if installed
#     2. a copy previously built from the vendored sources
#     3. otherwise it is missing: `pysdrlib build <driver>` builds one from the vendored sources (cmake, no network) and
#        caches it. Importing a driver never does that by itself (it can take minutes); PYSDRLIB_BUILD=auto allows it.

def user_cache(name: str) -> Path:
    """Per-user directory for the library pysdrlib builds (override the root with PYSDRLIB_CACHE)"""
    if _env.get("PYSDRLIB_CACHE"):
        return Path(_env.get("PYSDRLIB_CACHE")) / name
    if sys.platform == "win32":
        base = Path(_env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        base = Path(_env.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "pysdrlib" / name

def load_global(path):
    # RTLD_GLOBAL so the extension's undefined symbols resolve against it
    ctypes.CDLL(str(path), mode=getattr(ctypes, "RTLD_GLOBAL", 0))

CGROUP = Path("/sys/fs/cgroup")
CGROUP_SELF = Path("/proc/self/cgroup")
MEMINFO = Path("/proc/meminfo")

def cgroup_memory() -> list:
    """Bytes still to be had under each memory limit on this process's control group and the groups above it (a
    container's, a systemd unit's `MemoryMax`), cgroup v2 and v1. The file cache a group holds doesn't count as used: the
    kernel gives it up when memory is needed"""
    try:
        lines = CGROUP_SELF.read_text().splitlines()
    except OSError:
        lines = ["0::/"]
    found = []
    for line in lines:
        _, _, rest = line.partition(":")
        controllers, _, path = rest.partition(":")
        if not controllers:            # v2: one tree
            root, limit, used, cache = CGROUP, "memory.max", "memory.current", ("inactive_file", "active_file")
        elif "memory" in controllers.split(","):
            root, limit, used = CGROUP / "memory", "memory.limit_in_bytes", "memory.usage_in_bytes"
            cache = ("total_inactive_file", "total_active_file")
        else:
            continue
        parts = [p for p in PurePosixPath(path).parts if p not in ("/", "..")]
        for depth in range(len(parts), -1, -1):    # a container may show its own group as the root: look at every level
            group = root.joinpath(*parts[:depth])
            try:    # "max" (no limit) isn't a number
                most, taken = int((group / limit).read_text()), int((group / used).read_text())
            except (OSError, ValueError):
                continue
            try:
                stat = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
                taken -= sum(int(stat.get(name, 0)) for name in cache)
            except (OSError, ValueError):
                pass
            found.append(max(0, most - max(0, taken)))
    return found

def available_memory():
    """Bytes a build may use now: the machine's, or what a control group's limit leaves (`cgroup_memory`) if that is less.
    None where it can't be told"""
    found = []
    try:
        line = next(l for l in MEMINFO.read_text().splitlines() if l.startswith("MemAvailable:"))
        found.append(int(line.split()[1]) * 1024)
    except (OSError, StopIteration, ValueError, IndexError):
        if sys.platform == "win32":
            class Status(ctypes.Structure):   # MEMORYSTATUSEX
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong),
                            *((n, ctypes.c_ulonglong) for n in ("total", "available", "total_page", "available_page",
                                                                 "total_virtual", "available_virtual", "extended"))]
            status = Status(length=ctypes.sizeof(Status))
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                found.append(status.available)
        else:
            try:    # (all of it, where what is free isn't said: macOS)
                found.append(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
            except (OSError, ValueError):
                pass
    found += cgroup_memory()
    return min(found, default=None)

def build_jobs() -> int:
    """Compilers a vendor library's build runs at once: CMAKE_BUILD_PARALLEL_LEVEL if set, else one per processor, and no
    more than the memory has room for (`settings.utils.JOB_MEMORY` each). Never unlimited, which is what a bare `--parallel` asks of make"""
    asked = _env.get("CMAKE_BUILD_PARALLEL_LEVEL")
    if asked.isdecimal() and int(asked) > 0:
        return int(asked)
    cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
    memory = available_memory()
    return max(1, cpus if memory is None else min(cpus, memory // settings.utils.JOB_MEMORY))

def writable(path: Path) -> bool:
    """True if `path` (or the nearest existing parent) can be written"""
    while not path.exists() and path != path.parent:
        path = path.parent
    return os.access(path, os.W_OK)


def _replace(path: Path, write):
    """Replace `path` atomically with what `write(temporary path)` makes"""
    temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        write(temp)
        os.replace(temp, path)   # (not Path.replace: 3.10 binds os.replace at import, out of a test's reach)
    finally:
        temp.unlink(missing_ok=True)


@dataclass(frozen=True)
class Bundle:
    """What tools/bundle.py needs to know, beyond the build recipe, to put a library in a wheel.

    cmake_args are for Windows, with these filled in: `{root}` (where vcpkg installed the static
    packages), `{include}` and `{libusb}` (its libusb headers' folder and import library)."""
    windows: tuple                  # the vcpkg packages it needs
    deps: tuple = ("libusb",)       # Linux: what is built and linked in (bundle.py's SOURCES)
    cflags: str = ""                # Linux: extra compile flags
    ldflags: str = ""               # ... and link flags
    exports: str = ""               # Linux: a linker version script (what stays visible)
    cmake_args: tuple = ()          # Windows: arguments for CMake's configure step


@dataclass
class VendorLibrary:
    """A vendor library a device's extension needs, and how to find or build it"""
    name: str                       # `ctypes.util.find_library` name, and the cache directory
    source: Path                    # CMake project that builds it
    files: tuple                    # file names that are the library, preferred first
    help: str                       # what to tell the user when it can't be built
    build_globs: tuple = ()         # CMake output to cache (default: `files`)
    missing_hints: tuple = ()       # in an ImportError: the extension loaded but this library didn't
    driver: str = ""                # the driver it belongs to: what `pysdrlib build` takes
    note: str = ""                  # about building it ("takes several minutes")
    env: tuple = ()                 # (name, value) the library reads as it loads: set before, unless already set
    bundle: "Bundle | None" = None  # how a wheel carries it (tools/bundle.py refuses a library without)

    def cache_dirs(self):
        """Where a built library may live, preferred first: next to the package (dev checkouts), then the user cache. With
        PYSDRLIB_CACHE set, the directory it names comes first (and is the only one built into)"""
        package, user = PATH_LIB / self.name, user_cache(self.name)
        return [user, package] if _env.get("PYSDRLIB_CACHE") else [package, user]

    def build_dir(self):
        """The directory `build` caches into: PYSDRLIB_CACHE's if set, else the first of `cache_dirs` that can be
        written; None if that can't be"""
        dirs = self.cache_dirs()
        if _env.get("PYSDRLIB_CACHE"):
            dirs = dirs[:1]
        return next((d for d in dirs if writable(d)), None)

    def _first_file(self, directory: Path):
        """The first of `files` that `directory` holds, or None"""
        return next((directory / f for f in self.files if (directory / f).exists()), None)

    def find_cached(self):
        """Path of a previously built library, or None: the first copy built from these sources, else the first copy"""
        found = []
        for directory in self.cache_dirs():
            library = self._first_file(directory)
            if library is not None:
                found.append(library)
        return next((p for p in found if not self.is_stale(p)), found[0] if found else None)

    # A built copy is only as current as what it was built from: the vendored snapshot (its PROVENANCE names the upstream
    # commit), the CMake project, and any of pysdrlib's own sources beside it (`shim/`). Their hash is stamped beside the library
    # when it is built; a copy whose stamp differs (or has none) is stale and is rebuilt when building is allowed.
    def stamp_inputs(self):
        """The files whose content decides what gets built"""
        found = [p for p in (self.source / "CMakeLists.txt", self.source / "PROVENANCE", self.source.parent / "PROVENANCE")
                 if p.is_file()]
        return found + sorted(p for p in (self.source / "shim").rglob("*") if p.is_file())

    def fingerprint(self) -> str:
        """Hash of `stamp_inputs` (a missing input counts too, so removing one changes it)"""
        digest = hashlib.sha256()
        for path in self.stamp_inputs():
            digest.update(path.name.encode() + b"\0")
            digest.update(path.read_bytes() if path.is_file() else b"<missing>")
            digest.update(b"\0")
        return digest.hexdigest()[:16]

    def stamp_path(self, directory: Path) -> Path:
        return directory / f"{self.name}.stamp"

    def is_stale(self, library: Path) -> bool:
        """True if the cached `library` was built from other sources than the ones here (or before stamps existed)"""
        try:
            return self.stamp_path(Path(library).parent).read_text().strip() != self.fingerprint()
        except OSError:
            return True

    def available(self) -> bool:
        """True if the library can be loaded without building it (installed, or built before, even if stale)"""
        return self.locate() is not None

    def find_bundled(self):
        """The copy the installed wheel carries, or None (also for one left over from other sources)"""
        found = self._first_file(PATH_BUNDLED / self.name)
        return None if found is None or self.is_stale(found) else found

    def prefers_system(self) -> bool:
        """PYSDRLIB_SYSTEM_LIBS asks for the host's copy before the bundled one"""
        asked = {a.strip().lower() for a in _env.get("PYSDRLIB_SYSTEM_LIBS").split(",") if a.strip()}
        return any(map(_env.is_true, asked)) or bool(asked & {"all", self.name.lower(), (self.driver or self.name).lower()})

    def candidates(self):
        """The copies there are, as (kind, path or system name), in the order they are tried: kind is "system",
        "bundled", "cached" (built from these sources) or "stale" (built from older ones). Lazily: asking the system
        runs other programs, so it is left until its turn comes"""
        def system():
            name = ctypes.util.find_library(self.name)
            if name:
                yield "system", name
        fresh, old = [], []
        cached = self.find_cached()
        if cached is not None:
            if self.is_stale(cached):
                old.append(("stale", str(cached)))
            else:
                fresh.append(("cached", str(cached)))
        found = self.find_bundled()
        if found and not self.prefers_system():
            yield from fresh
            yield "bundled", str(found)
            yield from system()
        else:
            yield from system()
            yield from fresh
            if found:
                yield "bundled", str(found)
        yield from old

    def locate(self):
        """The copy `load` would take, as (kind, path) (see `candidates`), else None"""
        return next(self.candidates(), None)

    def not_built(self) -> str:
        """What to tell a user whose driver needs this library and it is not there"""
        driver = self.driver or self.name
        slow = f" ({self.note})" if self.note else ""
        return (f"{self.name} is not installed and has not been built. Run `pysdrlib build {driver}`{slow} to build the copy "
                f"that comes with pysdrlib, or install it with your package manager. (pysdrlib does not build it while "
                f"importing; set PYSDRLIB_BUILD=auto to have it do that on first use.) {self.help}")

    def is_missing(self, exc: ImportError) -> bool:
        """True if `exc` means the extension is there but this library's symbols aren't"""
        msg = str(exc).lower()
        return any(s in msg for s in ("undefined symbol", "symbol not found", "dll load failed", *self.missing_hints))

    def build(self, cmake_args=(), also=()) -> Path:
        """Build from the vendored sources out of tree (the package is never modified) and cache the
        result. Returns the library's path. Raises RuntimeError with instructions.
        cmake_args: more arguments for CMake's configure step. also: more of its output to keep (globs)"""
        if shutil.which("cmake") is None:
            raise RuntimeError(f"{self.name} was not found and building it needs `cmake`, which is not on PATH. {self.help}")
        if not (self.source / "CMakeLists.txt").exists():
            raise RuntimeError(f"The bundled {self.name} sources are missing from {self.source}: reinstall pysdrlib, or in a "
                               f"source checkout run `python tools/vendor.py snapshot {self.driver or self.name}`. {self.help}")
        target = self.build_dir()
        if target is None:
            tried = self.cache_dirs()[:1] if _env.get("PYSDRLIB_CACHE") else self.cache_dirs()
            raise RuntimeError(f"No writable place to cache {self.name} (tried {', '.join(map(str, tried))}); "
                               f"set PYSDRLIB_CACHE to a directory you can write. {self.help}")

        jobs = build_jobs()
        # (all of it on stderr: a program's stdout, `pysdrlib info --json` say, is its output, not the build's)
        print(f"{self.name}: compiling with {jobs} job(s) (CMAKE_BUILD_PARALLEL_LEVEL sets it)", file=sys.stderr, flush=True)
        # (on Windows the compiler's helpers can still hold the folder when it is done with: that is no failure)
        with tempfile.TemporaryDirectory(prefix=f"pysdrlib-{self.name}-", ignore_cleanup_errors=True) as tmp:
            try:
                sys.stderr.flush()
                subprocess.check_call(["cmake", "-S", str(self.source), "-B", tmp, "-DCMAKE_BUILD_TYPE=Release", *cmake_args],
                                      stdout=2)
                subprocess.check_call(["cmake", "--build", tmp, "--config", "Release", "--parallel", str(jobs)], stdout=2)
            except (subprocess.CalledProcessError, OSError) as exc:
                raise RuntimeError(f"Building {self.name} failed ({exc}). {self.help}") from exc
            built = [p for glob in (*(self.build_globs or self.files), *also) for p in Path(tmp).rglob(glob)]
            if not built:
                raise RuntimeError(f"The {self.name} build produced no library. {self.help}")
            try:
                self._install(built, target)
            except OSError as exc:   # (Windows can't replace a library a program has loaded)
                raise RuntimeError(f"Could not cache the built {self.name} in {target} ({exc}): close any program using "
                                   f"it and build again. {self.help}") from exc
        found = self._first_file(target)
        if found is None:
            raise RuntimeError(f"Could not find the built {self.name} in {target}. {self.help}")
        return found

    def _install(self, built, target: Path):
        """Put the built files into the cache directory `target`. Each is written beside its place and renamed over it, so
        a program that has the old library loaded keeps it, and no reader sees part of a file. The stamp is removed first
        and written last: an interrupted install leaves a copy that counts as stale"""
        target.mkdir(parents=True, exist_ok=True)
        stamp = self.stamp_path(target)
        stamp.unlink(missing_ok=True)
        for file in built:   # follows symlinks: soname files become real copies
            _replace(target / file.name, lambda temp, file=file: shutil.copy2(file, temp))
        text = self.fingerprint() + "\n"
        _replace(stamp, lambda temp: temp.write_text(text))

    def load(self, build=None) -> str:
        """Make the library's symbols available to the extension; returns a description of what was loaded: the first
        of `candidates` that loads. Builds the vendored sources only if none does, and only when `build` is true (None:
        when PYSDRLIB_BUILD is "auto"); otherwise a missing library is a RuntimeError saying how to build it."""
        if build is None:
            build = _env.flag("PYSDRLIB_BUILD") and not _NO_BUILD.get()
        for name, value in self.env:
            _env.set_default(name, value)
        broken = []   # copies that are there but don't load (a host library they need was upgraded, say)
        for kind, found in self.candidates():
            if kind == "stale" and build:   # rebuilt when allowed, else used with a warning
                continue
            try:
                load_global(found)
            except OSError as exc:
                broken.append(f"{found}: {exc}")
                continue
            if kind == "stale":
                driver = self.driver or self.name
                _compat.warn_outside(f"{self.name}{'' if driver == self.name else f' ({driver})'} was built from older sources than this pysdrlib's: run "
                                     f"`pysdrlib build --all` (or set PYSDRLIB_BUILD=auto) to rebuild it", StaleLibrary,
                                     (f"{PATH_MOD.absolute()}{os.sep}",))
            return f"system library {found}" if kind == "system" else f"{kind} {found}"
        if not build:
            if broken:
                raise RuntimeError(f"{self.name} is there but could not be loaded ({'; '.join(broken)}). Run "
                                   f"`pysdrlib build {self.driver or self.name} --force` to build it again. {self.help}")
            raise RuntimeError(self.not_built())
        built = self.build()
        try:
            load_global(built)
        except OSError as exc:
            raise RuntimeError(f"Built {built} but could not load it: {exc}. {self.help}") from exc
        return f"built {built}"


def import_device(package: str, module: str, attr: str, library: VendorLibrary):
    """`attr` from `module` (relative to `package`), finding or building `library` first if the
    extension it imports can't load without it. Raises ImportError with instructions."""
    def get():
        return getattr(importlib.import_module(module, package), attr)
    try:
        return get()
    except ImportError as first:
        if not library.is_missing(first):
            raise ImportError(
                f"{package}'s compiled extension is not available for this installation "
                "(e.g. an unsupported platform, or a source checkout that was never built). "
                "Install a wheel for your platform, or build it: `pysdrlib build` in a source checkout, else `pip install .`."
            ) from first
        try:
            library.load()
        except RuntimeError as exc:
            raise ImportError(str(exc)) from first
        return get()


# ------------------------------------------------------------------ the extensions (for setup.py)
# All C++ lives under here: include/ is shared, and each device (and samples) has a folder of its own
NATIVE = Path("csrc/pysdrlib_native")   # relative to the repository root, as setup.py wants them

# No fused multiply-add: the conversion must round exactly as the numpy reference does, on every CPU. And no
# FP traps, which nothing uses and which stop the encoder's clamps from being vectorised.
FP_FLAGS = [] if sys.platform == "win32" else ["-ffp-contract=off", "-fno-trapping-math"]

# The conversion's loops (include/convert/loops.inl), built once for any CPU and once with AVX2, into every extension
CONVERT = NATIVE / "convert"
CONVERT_DEPENDS = ("include/convert/loops.inl", "include/convert/table.hpp", "include/hardware_format.hpp")
# The air's mixing loops (include/air/mix_loops.inl), built for any CPU, with AVX2 and with AVX-512, into the sample extension
AIR = NATIVE / "air"
AIR_DEPENDS = ("include/air/mix_loops.inl", "include/air/mix.hpp")
# pysdrlib's FFT (include/pysdrlib/fft, shipped in the package: `pysdrlib.get_include`), built for any CPU and with AVX2,
# into every extension: the DDC's complex transforms
FFT = NATIVE / "fft"
INCLUDE = Path("src/pysdrlib/include")
DSP_AVX2 = NATIVE / "dsp" / "vec_avx2.cpp"   # (the DDC's filter and mixer loops with AVX2, built alongside)
FFT_DEPENDS = ("pysdrlib/fft/kernel.inl", "pysdrlib/fft/table.hpp")
# PFFFT (tools/vendor/pffft), the DDC's transform of real samples, under the DDC (include/dsp/ddc.hpp): compiled once, as C, into every extension too
PFFFT = NATIVE / "pffft"
PFFFT_SOURCES = ("pffft.c", "pffft_common.c")


def build_ext_command():
    """setup.py's build_ext: the conversion's loops compiled once (convert_avx2.cpp alone with the AVX2 flag, on x86-64),
    and PFFFT, before the extensions, which all link them (a file per build: several extensions compiling the same object
    at once, in parallel, would race)"""
    from setuptools.command.build_ext import build_ext
    try:
        from setuptools.modified import newer_group
    except ImportError:   # (setuptools < 69)
        from distutils.dep_util import newer_group

    class BuildExt(build_ext):
        def build_extensions(self):
            objects = [*self._convert_objects(newer_group), *self._fft_objects(newer_group), *self._pffft_objects(newer_group)]
            air = self._air_objects(newer_group)
            for ext in self.extensions:
                mine = objects + (air if ext.name.endswith("._samples") else [])   # (the air's loops are the sample extension's alone)
                ext.extra_objects = [*ext.extra_objects, *mine]
                ext.depends = [*ext.depends, *mine]
            super().build_extensions()

        def _convert_objects(self, newer):
            msvc = self.compiler.compiler_type == "msvc"
            x86 = self.plat_name.lower().endswith(("x86_64", "amd64"))   # (a universal macOS build has an ARM half)
            common = ["/std:c++17", "/O2", "/EHsc"] if msvc else ["-std=c++17", "-O3", "-fvisibility=hidden", *FP_FLAGS]
            objects = []
            for name in ("convert_base.cpp", "convert_avx2.cpp"):
                src = (CONVERT / name).as_posix()
                # The generic build for x86-64 proper (-march=x86-64): a compiler that targets more by default (a distro's
                # x86-64-v3) would build AVX2 into it, and it has to run on any CPU (MSVC targets plain x86-64 already)
                wide = x86 and "avx2" in name
                flags = common + ((["/arch:AVX2"] if msvc else ["-mavx2"]) if wide else
                                  ["-march=x86-64", "-mtune=generic"] if x86 and not msvc else [])
                obj = self.compiler.object_filenames([src], output_dir=self.build_temp)[0]
                if self.force or newer([src, *_posix(*(NATIVE / d for d in CONVERT_DEPENDS))], obj):
                    self.compiler.compile([src], output_dir=self.build_temp, include_dirs=_posix(NATIVE / "include", INCLUDE),
                                          extra_postargs=flags)
                objects.append(obj)
            return objects

        def _fft_objects(self, newer):
            """The FFT's kernel, once for any CPU and, on x86-64, with AVX2 (as the conversion's), and the DDC's AVX2 loops"""
            msvc = self.compiler.compiler_type == "msvc"
            x86 = self.plat_name.lower().endswith(("x86_64", "amd64"))
            common = ["/std:c++17", "/O2", "/EHsc"] if msvc else ["-std=c++17", "-O3", "-fvisibility=hidden", *FP_FLAGS]
            objects = []
            for src in ((FFT / "fft_base.cpp").as_posix(), (FFT / "fft_avx2.cpp").as_posix(), DSP_AVX2.as_posix()):
                name = Path(src).name
                wide = x86 and "avx2" in name
                flags = common + ((["/arch:AVX2"] if msvc else ["-mavx2"]) if wide else
                                  ["-march=x86-64", "-mtune=generic"] if x86 and not msvc else [])
                obj = self.compiler.object_filenames([src], output_dir=self.build_temp)[0]
                depends = [*(INCLUDE / d for d in FFT_DEPENDS), NATIVE / "include" / "dsp" / "vec_avx2.hpp"]
                if self.force or newer([src, *_posix(*depends)], obj):
                    self.compiler.compile([src], output_dir=self.build_temp, include_dirs=_posix(INCLUDE, NATIVE / "include"),
                                          extra_postargs=flags)
                objects.append(obj)
            return objects

        def _air_objects(self, newer):
            """The air's mixing loops (include/air/mix_loops.inl), once for any CPU and, on x86-64, with AVX2 and with AVX-512:
            the flags go to the one file of each, as the conversion's"""
            msvc = self.compiler.compiler_type == "msvc"
            x86 = self.plat_name.lower().endswith(("x86_64", "amd64"))
            common = ["/std:c++17", "/O2", "/EHsc"] if msvc else ["-std=c++17", "-O3", "-fvisibility=hidden", "-fno-math-errno", *FP_FLAGS]   # (no errno: sqrt is an instruction, so it vectorizes)
            wide = {"mix_avx2.cpp": ["/arch:AVX2"] if msvc else ["-mavx2"],
                    "mix_avx512.cpp": ["/arch:AVX512"] if msvc else ["-mavx2", "-mavx512f", "-mavx512dq", "-mavx512bw", "-mavx512vl", "-mprefer-vector-width=512"]}
            objects = []
            for name in ("mix_base.cpp", "mix_avx2.cpp", "mix_avx512.cpp"):
                src = (AIR / name).as_posix()
                flags = common + (wide[name] if x86 and name in wide else ["-march=x86-64", "-mtune=generic"] if x86 and not msvc else [])
                obj = self.compiler.object_filenames([src], output_dir=self.build_temp)[0]
                if self.force or newer([src, *_posix(*(NATIVE / d for d in AIR_DEPENDS), INCLUDE / "pysdrlib" / "convert" / "cpu.hpp")], obj):
                    self.compiler.compile([src], output_dir=self.build_temp, include_dirs=_posix(NATIVE / "include", INCLUDE), extra_postargs=flags)
                objects.append(obj)
            return objects

        def _pffft_objects(self, newer):
            # Its SIMD is the platform's baseline, nothing to choose at run time: SSE on x86-64, and NEON on 64-bit ARM, which
            # it takes when told it may (a universal macOS build has both)
            msvc = self.compiler.compiler_type == "msvc"
            flags = ["/O2"] if msvc else ["-O3", "-fvisibility=hidden", "-fPIC"]
            if not msvc and (platform.machine().lower() in ("aarch64", "arm64") or sys.platform == "darwin"):
                flags.append("-DPFFFT_ENABLE_NEON")   # (32-bit ARM needs -mfpu: the scalar code there)
            objects = []
            for name in PFFFT_SOURCES:
                src = (PFFFT / name).as_posix()
                obj = self.compiler.object_filenames([src], output_dir=self.build_temp)[0]
                if self.force or newer([src, *_posix(*PFFFT.rglob("*.h"))], obj):
                    self.compiler.compile([src], output_dir=self.build_temp, extra_postargs=flags)
                objects.append(obj)
            return objects

    return BuildExt


def _posix(*paths) -> list:
    """Paths as setuptools takes them: strings, with forward slashes"""
    return [Path(p).as_posix() for p in paths]


def import_library(device: str):
    """The import library of the DLL tools/bundle.py built for a driver, which its extension links against on Windows,
    or None (not built: the extension can't be)"""
    name = importlib.import_module(f"pysdrlib._ext.{device}").LIB.name
    path = PATH_BUNDLED / name / f"{name}.lib"
    return path if path.is_file() else None


def pybind_extension(device: str, header_dir, header, extra_sources=(), include_dirs=(), libraries=()):
    """The pybind11 Extension for `pysdrlib.<device>.lib._<device>` (setup.py). Does no building and
    does not link the vendor library: its symbols stay undefined and are resolved when the library is
    loaded at import time. Windows can't leave them so: there it links against the DLL's import library
    (`import_library`), and the DLL is loaded first all the same. `extra_sources`: more files in the device's folder (a C shim). `include_dirs`: more header directories
    (generated headers). Sources are `<device>_pybind.cpp` and `<device>_device.{cpp,hpp}` in
    `csrc/pysdrlib_native/<device>`, compiled against the vendor's `header` in `header_dir` (repo-relative).
    A device with no vendor library (tcpiq) passes None for both: nothing is left undefined, so it builds everywhere.
    `libraries`: system libraries to link (e.g. ws2_32 on Windows)."""
    from pybind11.setup_helpers import Pybind11Extension

    src, shared = NATIVE / device, NATIVE / "include"
    vendor = header_dir is not None
    headers = [Path(header_dir)] if vendor else []
    windows = sys.platform == "win32"
    link = import_library(device) if vendor and windows else None
    return Pybind11Extension(
        name=f"pysdrlib.{device}.lib._{device}",
        sources=_posix(src / f"{device}_pybind.cpp", src / f"{device}_device.cpp", *(src / f for f in extra_sources)),
        include_dirs=_posix(*headers, *include_dirs, shared, src, INCLUDE, PFFFT),
        depends=_posix(src / f"{device}_device.hpp", *(d / header for d in headers), shared / "rtl_tuners.hpp",
                       shared / "dsp" / "ddc.hpp", shared / "dsp" / "vec.hpp",
                       INCLUDE / "pysdrlib" / "fft" / "fft.hpp", INCLUDE / "pysdrlib" / "fft" / "table.hpp",
                       *(shared / f"hardware_{part}.hpp"
                         for part in ("wrapper", "threaded", "pybind", "format", "convert", "rx", "ring", "tx")),
                       INCLUDE / "pysdrlib" / "convert" / "cpu.hpp", shared / "convert" / "table.hpp"),
        libraries=list(libraries),
        # windows.h defines min and max as macros, which std::min and std::max then trip over
        define_macros=[("NOMINMAX", None)] if windows else [],
        # macOS leaves them undefined with a flag. Windows without the import library can't link: skip the extension
        # there rather than fail the whole build (importing the device then explains it). Elsewhere errors are fatal.
        extra_link_args=[str(link)] if link else
                        ["-undefined", "dynamic_lookup"] if vendor and sys.platform == "darwin" else [],
        extra_compile_args=list(FP_FLAGS),   # (its own: Pybind11Extension adds to it)
        cxx_std=17,
        optional=vendor and windows and link is None,
    )


def samples_extension():
    """The pybind11 Extension for `pysdrlib.base.lib._samples` (setup.py): the sample conversion and ring
    that pysdrlib.base.convert calls, and the hardware-less device pysdrlib.sim streams through. It depends on no vendor library, so unlike the
    devices' it is always built and always works."""
    from pybind11.setup_helpers import Pybind11Extension

    src, shared = NATIVE / "samples", NATIVE / "include"
    return Pybind11Extension(
        name="pysdrlib.base.lib._samples",
        sources=_posix(src / "samples_pybind.cpp"),
        include_dirs=_posix(shared, INCLUDE, PFFFT),
        depends=_posix(INCLUDE / "pysdrlib" / "fft" / "fft.hpp", INCLUDE / "pysdrlib" / "fft" / "table.hpp",
                       shared / "dsp" / "ddc.hpp", shared / "dsp" / "vec.hpp", shared / "air" / "mix.hpp", *(shared / f"hardware_{part}.hpp"
                         for part in ("format", "convert", "ring", "shm", "wrapper", "pybind", "rx", "tx")),
                       INCLUDE / "pysdrlib" / "convert" / "cpu.hpp", shared / "convert" / "table.hpp"),
        extra_compile_args=list(FP_FLAGS),   # (its own: Pybind11Extension adds to it)
        cxx_std=17,
    )


def driver_extensions():
    """Every device's Extension (setup.py): one for each `_ext/<name>.py` that has a `get()` returning one. A module
    whose `get()` returns None is a driver still being written (see `pysdrlib.scaffold`) and is left out of the build."""
    found = []
    for path in sorted(Path(__file__).parent.glob("*.py")):
        if path.stem in ("__init__", "utils", "settings"):
            continue
        get = getattr(importlib.import_module(f"pysdrlib._ext.{path.stem}"), "get", None)
        ext = get() if get else None
        if ext is not None:
            found.append(ext)
    return found
