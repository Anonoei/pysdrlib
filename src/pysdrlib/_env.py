"""The environment variables pysdrlib reads, all of them through here. Read when called, never at import, so setting one
while running takes effect. Standard library only (setup.py and tools/ load this without the package's dependencies).
(Writing one for a vendor library to read stays with the code that needs it, and goes through `set_ours` or
`set_default`, which mark it as pysdrlib's: a child process inherits it, and can tell it was not the user's choice.)

A variable that switches something on is on for "1", "true", "yes", "on" or "auto" (in any case), and off otherwise.
"""
import os

TRUE = ("1", "true", "yes", "on", "auto")
MARK = "PYSDRLIB_SET_"   # + name: the value pysdrlib put in `name`

def get(name: str, default: str = "") -> str:
    """`name`'s value, else `default`"""
    return os.environ.get(name, default)

def is_true(value: str) -> bool:
    """`value` switches something on"""
    return value.strip().lower() in TRUE

def flag(name: str) -> bool:
    """`name` is set to something that switches it on"""
    return is_true(get(name))

def set_ours(name: str, value: str):
    """Put pysdrlib's own choice in `name`"""
    os.environ[name] = os.environ[MARK + name] = value

def unset_ours(name: str):
    """Take `name` out of the environment again (a value `set_ours` put there for a while)"""
    os.environ.pop(name, None)
    os.environ.pop(MARK + name, None)

def set_default(name: str, value: str):
    """`set_ours`, unless `name` is set already"""
    if name not in os.environ:
        set_ours(name, value)

def ours(name: str) -> bool:
    """`name` still holds what pysdrlib (this process or a parent) put there"""
    mine = os.environ.get(MARK + name)
    return mine is not None and mine == os.environ.get(name)

def set_variables(prefix: str = "PYSDRLIB_") -> dict:
    """{name: value} of every variable set whose name starts with `prefix` (not the marks `set_ours` leaves)"""
    return {k: v for k, v in sorted(os.environ.items()) if k.startswith(prefix) and not k.startswith(MARK)}
