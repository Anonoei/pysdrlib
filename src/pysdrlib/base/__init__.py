"""The generic layer every driver is made of. `import pysdrlib.base` loads nothing until a part of it is used"""
import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .device import Device
    from .formats import Formats

_EXPORTS = {"Device": ".device", "Formats": ".formats"}

def __getattr__(name):
    if name in _EXPORTS:
        value = getattr(importlib.import_module(_EXPORTS[name], __name__), name)
    elif not name.startswith("__"):   # a submodule
        try:
            value = importlib.import_module(f".{name}", __name__)
        except ModuleNotFoundError as e:
            if e.name != f"{__name__}.{name}":
                raise
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
