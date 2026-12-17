"""The environment variables pysdrlib reads, all of them through here. Read when called, never at import, so setting one
while running takes effect. Standard library only (setup.py and tools/ load this without the package's dependencies).
Writing one (for a vendor library to read) goes through here too: `set_ours` or `set_default` for pysdrlib's own choice,
marked so that a child process inherits it and can tell it was not the user's, and `put` for what the user asked for.

A variable that switches something on is on for "1", "true", "yes", "on" or "auto" (in any case), and off otherwise.
"""
import os

# Every variable pysdrlib (and its tests and builds) reads, and what it does: the environment reference page is written from
# this (tools/gen_docs.py), and a test fails for a PYSDRLIB_ name in the code that is not here
VARIABLES = {
    "PYSDRLIB_BUILD": "`auto` builds a missing vendor library on first use (importing a driver builds nothing otherwise)",
    "PYSDRLIB_CACHE": "Where vendor libraries are built (`DIR`)",
    "PYSDRLIB_STRICT": "`1`: every radio opened refuses a value out of range (`err.InvalidValue`) instead of clamping it with a warning (`sdr.strict`; `open(strict=False)` turns it off for one)",
    "PYSDRLIB_SERVERS": "Servers `discover()` asks, separated by commas or spaces",
    "PYSDRLIB_RADIO": "The radio `pysdrlib.open()`, and a command given none, opens: a driver or a target (`radiohost/`)",
    "PYSDRLIB_NO_PLUGINS": "`1`: ignore drivers from other packages",
    "PYSDRLIB_SHM_DIR": "Where shared-memory streams are listed (default: `pysdrlib-shm` in the temporary directory)",
    "PYSDRLIB_IMAGES": "`auto` fetches a radio's missing firmware and FPGA images when it is opened",
    "PYSDRLIB_UHD_TX_CAL": "`auto`: a B2xx runs the AD9361's TX quadrature calibration whenever UHD would (it puts a short carrier pulse on the air)",
    "PYSDRLIB_SYSTEM_LIBS": "`1`: load the system's vendor libraries before the wheel's (or a comma-separated list of driver names)",
    "PYSDRLIB_SIMD": "Caps the vector level the sample conversions, the DDC and the FFT run at (`generic`, `avx2`...): the CPU's widest is used otherwise",
    "PYSDRLIB_BUNDLE_REUSE": "`1`: `tools/bundle.py` keeps a vendor library it built before while nothing that goes into it has changed (a build's, not a user's)",
    "PYSDRLIB_HW": "`1`: the tests also run on the radios attached (each skips when its radio is absent)",
    "PYSDRLIB_TX": "`1`: with `PYSDRLIB_HW`, the tests that transmit run too",
    "PYSDRLIB_TEST_WORKERS": "The number of workers `pytest -n auto` starts (default: half the cores, all on CI)",
    "PYSDRLIB_TEST_SHARD": "`1/2`: the tests run are every second one from the first (how CI splits a pass)",
    "CMAKE_BUILD_PARALLEL_LEVEL": "Build jobs of a vendor library",
    "UHD_IMAGES_DIR": "USRP firmware and FPGA images of your own",
    "BLADERF_SEARCH_DIR": "bladeRF FPGA images of your own",
    "UHD_LOG_CONSOLE_LEVEL": "UHD's console log level",
}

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

def put(name: str, value):
    """Set `name` to what the user asked for, unmarked (None: take it out)"""
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value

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
