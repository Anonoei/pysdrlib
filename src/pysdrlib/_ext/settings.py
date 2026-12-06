"""Tuning values of `pysdrlib._ext`, a class a module (docs/contributing.md, Settings)"""

class utils:
    JOB_MEMORY = 1 << 30   # what one compiler of a vendor library may need (UHD's C++ is the heaviest)
