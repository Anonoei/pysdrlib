"""What `builder.py` does that is this project's own. `builder.py` is the same file in pysdrlib, RPPS and pyspecan: this one isn't.

Every command is the arguments of this Python (`["-m", "pip", ...]`, `["setup.py", ...]`), run from the project's root.
"""
# run by -s, after the package and its dev extras are installed
SETUP = []

# run by -c, in order; empty: there is no -c
COMPILE = [
    ["-m", "pip", "install", "setuptools>=77", "numpy", "pybind11>=2.13"],   # build_ext runs without build isolation
    ["setup.py", "build_ext", "-i"],
]

# -v: True keeps the version at the next release's .dev0 between releases (M/m/p open it, f makes it the release);
# False bumps straight to the next release
DEV_VERSIONS = True

# actions of this project's own that take a name: (short flag, long flag, help, the command, which the name is added to)
ACTIONS = [
    ("-n", "--new-device", "generate the skeleton of a new driver", ["-m", "pysdrlib.scaffold"]),
]
