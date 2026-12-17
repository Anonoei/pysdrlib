"""What the oldest Python this package runs on doesn't have, once. Drop with the version that needs it. Imports only the
standard library: `setup.py` reaches it through `_ext`, before any dependency is installed"""
import enum
import sys
import warnings

if sys.version_info >= (3, 11):
    StrEnum = enum.StrEnum
else:
    class StrEnum(str, enum.Enum):
        """`enum.StrEnum`: a member formats and compares as its value. (Before 3.12, `x in` the class raises for an `x`
        that is no member: ask `x in tuple(cls)`)"""
        __str__ = str.__str__
        __format__ = str.__format__

        @staticmethod
        def _generate_next_value_(name, start, count, last_values):
            return name.lower()

def warn_outside(message, category, prefixes: tuple):
    """`warnings.warn`, attributed to the first caller whose file is under none of `prefixes` (3.12's
    `skip_file_prefixes`)"""
    if sys.version_info >= (3, 12):
        warnings.warn(message, category, skip_file_prefixes=prefixes)
        return
    frame, level = sys._getframe(1), 2
    while frame is not None:
        name = frame.f_code.co_filename
        internal = "importlib" in name and "_bootstrap" in name   # (`stacklevel` doesn't count these)
        if not internal:
            if not name.startswith(prefixes):
                break
            level += 1
        frame = frame.f_back
    warnings.warn(message, category, stacklevel=level)

__all__ = ["StrEnum", "warn_outside"]
