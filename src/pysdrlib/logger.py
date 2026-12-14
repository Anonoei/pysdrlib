"""pysdrlib's loggers: `pysdrlib.<name>` in the standard `logging` hierarchy.

As a library pysdrlib adds no handlers of its own: its warnings reach stderr through `logging`'s last resort until the
program configures logging (`logging.basicConfig(...)`, or handlers on the `pysdrlib` logger), and then go wherever the
program sends them. A program that only wants pysdrlib's own log on a stream (the `pysdrlib server` command) calls
`configure`, and `unconfigure` when it is done.
"""
import logging
import logging.handlers
import os
from pathlib import Path

LOG_LEVEL_TRACE = 5

logging.addLevelName(LOG_LEVEL_TRACE, "TRACE")

class TraceLogger(logging.Logger):
    def trace(self, msg, *args, **kwargs):
        if self.isEnabledFor(LOG_LEVEL_TRACE):
            self._log(LOG_LEVEL_TRACE, msg, args, **kwargs)

formatter = logging.Formatter(
    "%(asctime)s <%(name)s> %(levelname)s: %(message)s",
    datefmt="%Y%m%d_%H%M%S"
)

ROOT = "pysdrlib"
root = logging.getLogger(ROOT)
_configured = None      # (handler, the root's level and propagate before configure)

class _LogFile(logging.handlers.RotatingFileHandler):
    def rotate(self, source, dest):
        try:
            super().rotate(source, dest)
        except OSError:     # (Windows: something is reading the file; go on appending to it)
            pass

def configure(level=logging.INFO, stream=None, timestamps=True, path=None, max_bytes=0) -> logging.Handler:
    """Send pysdrlib's log at `level` and above to `stream` (default stderr), or to the file `path` (which moves to `path.1` past `max_bytes`; 0: never), and nowhere else, replacing what an earlier
    `configure` set up: `pysdrlib server` uses this so a service's journal shows what it is doing. timestamps=False leaves
    them to journald. Undo with `unconfigure`."""
    global _configured
    if path is None:
        handler = logging.StreamHandler(stream)
    else:   # (opened first: one that can't be leaves things as they were)
        Path(path).resolve().parent.mkdir(parents=True, exist_ok=True)
        handler = _LogFile(path, maxBytes=max_bytes, backupCount=1, encoding="utf-8")
    before = unconfigure()
    handler.setLevel(level)
    handler.setFormatter(formatter if timestamps else logging.Formatter("<%(name)s> %(levelname)s: %(message)s"))
    _configured = (handler, root.level, root.propagate) if before is None else (handler, *before)
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False      # it has its own output now: not also the program's
    return handler

def unconfigure():
    """Remove what `configure` set up, leaving the `pysdrlib` logger as it was before. -> its (level, propagate) then, or
    None when nothing was configured"""
    global _configured
    if _configured is None:
        return None
    handler, level, propagate = _configured
    _configured = None
    root.removeHandler(handler)
    handler.flush()
    if isinstance(handler, _LogFile):
        handler.close()
    root.setLevel(level)
    root.propagate = propagate
    return level, propagate

def new(name: str, level=None) -> TraceLogger:
    """The logger `pysdrlib.<name>`. level: its own level (default: inherit, from the `pysdrlib` logger and up)"""
    logger = logging.getLogger(f"{ROOT}.{name}")
    if not isinstance(logger, TraceLogger):
        logger.__class__ = TraceLogger      # only adds `trace`: no state of its own
    if level is not None:
        logger.setLevel(level)
    return logger

def attempt(log, call, default=None, what="", catch=Exception):
    """`call()`, or `default` where it raises `catch`: logged at debug with what it was for (`what`) and the traceback, so a
    failure that a caller is right to go on past can still be found with `logging.basicConfig(level=logging.DEBUG)`"""
    try:
        return call()
    except catch:
        log.debug("%s failed: using %r", what or getattr(call, "__name__", "call"), default, exc_info=True)
        return default
