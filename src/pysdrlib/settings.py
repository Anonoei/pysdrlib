"""Tuning values of pysdrlib's root modules, a class a module (docs/contributing.md, Settings)"""

class targets:
    PORT = 5555   # a server's C2 port, where an address names none

class choose:
    OVER = 0.1    # cost of a radio that can only do more rate than wanted (it has to run faster than the program asked)

class recording:
    CHUNK_SAMPLES = 65536   # samples `record` (and `pysdrlib client tx`) takes at a time

class reset:
    SETTLE = 4.0   # seconds a radio takes to come back after a USB reset (`pysdrlib reset`)

class bench:
    REPEAT = 5   # times `pysdrlib bench` measures each thing (the best is kept)

class fft:
    THREADS = 4            # the most threads a batch of transforms (`pysdrlib.fft`) is spread over
    THREAD_POINTS = 65536  # points of work that make a thread worth starting (a batch of fewer runs in the caller's thread)

class group:
    LEAD = 2.0               # seconds from the latest clock to the start time of `RxGroup.start`, when `at` isn't given
    CLOCK_AGREE = 1e-3       # seconds the radios' clocks may differ before the start is refused
    PPS_WAIT = 1.2           # seconds to let a PPS edge set the radios' time (one edge a second)
    SAMPLE_TOLERANCE = 0.5   # samples: how far apart two blocks' first instants may be and still be "the same"
    EVENTS = 100             # the events `RxGroup.events` keeps (the newest)

class radios:
    INTERVAL = 2.0     # seconds between looks at the radios (`RadioBrowser`): the whole wait where nothing says one came or went
    DEBOUNCE = 0.3     # seconds a burst of the system's USB messages is waited out before the look they ask for
    MISSES = 2         # looks in a row a server may not answer before the radios it had are gone
    TIMEOUT = 2.0      # seconds each server is given to answer a look
