"""One line saying how far long work is, on stderr: redrawn in place on a terminal, else a line now and then

    from pysdrlib.status import Status, short

    with Status(lambda: f"{short(total, 'S')} done") as status:
        for block in blocks:
            total += len(block)
            status.update()
"""
import contextlib
import logging
import os
import shutil
import sys
import time
import warnings

from . import units

__all__ = ["Status", "short", "redraws"]

def redraws(stream):
    """Whether a line already written to `stream` can be redrawn: a terminal that takes ANSI codes (a Windows console is
    told to)"""
    if stream is None or not stream.isatty():   # (None: no console, as under pythonw)
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        handle, mode = wintypes.HANDLE(msvcrt.get_osfhandle(stream.fileno())), wintypes.DWORD()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))   # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except (ImportError, OSError, ValueError):
        return False

def short(value, unit):
    """`value` to three figures, with its prefix: "17.3 MB" """
    return units.format(float(f"{value:.3g}"), unit)

class Status:
    """`with Status(line, show) as status:` then `status.update()` as work goes; `line()` says what to show. show: None
    only on a terminal, True also as plain lines elsewhere (every `every` seconds), False never. Warnings and log
    messages meanwhile get lines of their own"""
    def __init__(self, line, show=None, stream=None, every=5.0):
        self.line = line
        self.stream = stream or sys.stderr
        self.tty = redraws(self.stream)
        self.show = self.stream is not None and (self.tty if show is None else show)
        self.every = 0.2 if self.tty else every
        self.last = time.monotonic()
        self.drawn = False
        self._warnings = self._records = None

    def __enter__(self):
        if self.show:
            self._warnings = previous = warnings.showwarning
            def showwarning(*args, **kwargs):
                self.clear()
                previous(*args, **kwargs)
            warnings.showwarning = showwarning
            # (the one place every log record passes through, whichever logger and handler it goes to)
            self._records = make = logging.getLogRecordFactory()
            def record(*args, **kwargs):
                self.clear()
                return make(*args, **kwargs)
            logging.setLogRecordFactory(record)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if self._warnings is not None:
            warnings.showwarning, self._warnings = self._warnings, None
            logging.setLogRecordFactory(self._records)
            with contextlib.suppress(OSError, ValueError):
                self.draw()   # how it ended stays
            self.drawn = False

    def update(self):
        if self.show and time.monotonic() - self.last >= self.every:
            self.draw()

    def draw(self):
        if not self.show:
            return
        if self.tty:
            width = shutil.get_terminal_size().columns - 1
            up = "\x1b[1F" if self.drawn else ""
            self.stream.write(f"{up}{self.line()[:width]}\x1b[K\n")
            self.drawn = True
        else:
            self.stream.write(self.line() + "\n")
        self.stream.flush()
        self.last = time.monotonic()

    def clear(self):
        """Before something else is written: the line comes back after it"""
        if self.drawn:
            self.stream.write("\x1b[1F\x1b[J")
            self.stream.flush()
            self.drawn = False
            self.last = 0.0
