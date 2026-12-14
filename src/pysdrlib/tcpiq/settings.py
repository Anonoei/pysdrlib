"""Tuning values of `pysdrlib.tcpiq`, a class a module (docs/contributing.md, Settings)"""

class tcpiq:
    RATE_TOLERANCE = 0.05   # warn when samples arrive this far (relatively) from the declared rate ...
    RATE_WINDOWS = 3        # ... in this many measurements in a row (about a second each)
    WATCH = 0.5             # seconds between looks at the connection, to log what happens to it
