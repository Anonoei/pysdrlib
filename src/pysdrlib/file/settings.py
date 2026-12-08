"""Tuning values of `pysdrlib.file`, a class a module (docs/contributing.md, Settings)"""

class preroll:
    MAX_SAMPLES = 64 * 1024 * 1024   # samples a PreRoll holds at most, unless told otherwise (512 MiB of complex64)
