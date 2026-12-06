"""Tuning values of `pysdrlib.shm`, a class a module (docs/contributing.md, Settings)"""

class ring:
    MIN_CAPACITY = 1 << 18   # samples
    MAX_CAPACITY = 1 << 24

class stream:
    ANCHORS = 8              # earlier generations whose time anchor the manifest keeps
