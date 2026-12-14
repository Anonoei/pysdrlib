"""Tuning values of `pysdrlib.remote`, a class a module (docs/contributing.md, Settings)"""

class control:
    TIMEOUT = 5.0              # seconds a request waits for its reply, unless the caller says
    PROBE = 1.0                # seconds a TCP connection may take, to tell why a server didn't answer (`unreachable`)

class cli:
    LOG_BYTES = 10 << 20       # `pysdrlib server --log-file`'s file moves to `.1` past this

class client:
    QUEUE_SECONDS = 0.5        # [s] of samples waiting past which a read that needs no more takes nothing in
    TX_FLUSH_STALL = 3.0       # seconds `stop_tx(drain=True)` waits on a server that has stopped taking what was written
    TX_DRAIN_SECONDS = 10.0    # and how much longer than a call it gives the server's radio to send what it holds
    MEASURE_SECONDS = 4.0      # how much longer than `timeout` a server may take over each run of `measure_tx_rx_latency`
    FIND_GAIN_SECONDS = 30.0   # how much longer than `timeout` a server may take over `find_gain`
    GAIN_CACHE = 0.25          # [s] a gain the radio was asked for stays as it was said, for the start gain of blocks read as the newest (`Device._gain_now`)
    NEWS_QUIET = 1.0           # [s] after a read, the server's news of controls is not said: the blocks read carried them
    NEWS_POLL = 0.25           # [s] between a news listener's looks at whether the device was closed
    STALL_TIMEOUT = 2.0        # seconds without samples before `read` asks the server why (RemoteDevice.stall_timeout)
    CLOCK_ROUNDS = 8           # exchanges `sync_clock` makes (the quickest, least delayed, sets the offset)
    CLOCK_MAX_AGE = 60.0       # seconds an offset of the server's clock is used before a timed start finds it again
    PROBE_TIMEOUT = 2.0        # seconds to wait for its answer before the server counts as gone
    RECONNECT_SECONDS = 60.0   # how long `RemoteDevice(reconnect=True)` tries to reach the server again before err.Lost
    RECONNECT_FIRST = 0.5      # seconds before its second try, doubling ...
    RECONNECT_MAX_DELAY = 5.0  # ... up to this
    OPEN_TIMEOUT = 30.0        # seconds the server may take to open a radio (a USRP's first open loads its FPGA), when
                               # the client's `timeout` is less

class discovery:
    CHECK = 5.0                # seconds between a `Browser`'s tries to connect to each server it lists ...
    MISSES = 2                 # ... and how many in a row must fail before it is no longer listed

class receive:
    STALE_LIMIT = 512          # blocks of the last stream that may still arrive after a new one is announced in a reply

class server:
    LEASE = 15.0            # seconds: how long a silent controller keeps control, and an unused device of a client stays open
    RECLAIM_GRACE = 120.0   # seconds after its lease ran out that a controller coming back has control again (if unclaimed)
    MAX_DEVICES = 32        # devices one server hosts at once (each has three sockets and three threads)
    DEVICE_PORTS_AFTER = 10   # `pysdrlib server`'s device ports start this far above its C2 port (5556-5564: relays')
    POLL_MS = 100           # how long a thread waits on its socket at a time, between checks for `stop`
    IDLE_SLEEP = 0.002      # a pause after an error, so a failing device is not retried in a tight loop
    # The C2 thread answers everyone, so it never waits long on one device (a wedged radio can block a call for a minute):
    SLOW_REQUEST = 1.0      # seconds a request to the C2 thread may take before the log says so (everyone waited for it)
    CLOSE_WAIT = 1.0        # how long a close request waits for the device before replying anyway (well inside client timeouts)
    TAP_WAIT = 1.0          # how long an open_tap request waits for the radio to be free before saying it is busy

class worker:
    STATUS_WAIT = 0.1       # how long `list` waits for a busy device before showing its last known status
    # What a message on each socket may weigh (bytes): a larger one is refused by ZeroMQ, which drops the connection
    MAX_REQUEST_BYTES = 1 << 20      # a JSON request on the C2 or a control socket
    MAX_TX_BLOCK_BYTES = 4 << 20     # a block of samples to transmit (protocol.MAX_BLOCK_SAMPLES of complex64 is 1 MiB)
    MAX_FIND_GAIN_SAMPLES = 1 << 22  # what each of `find_gain`'s reads (count, confirm, skip) may be through a server
    MAX_CALL_SECONDS = 30.0          # the longest a read inside a remote call waits for samples

class publisher:
    SHM_SECONDS = 0.25      # a shared-memory ring holds this much of the stream at the device's highest rate
    LOCK_MIN = 0.25        # [s] the least between the server's looks at its radio's reference lock (for a stream start or a setting that changed)
    OVERLOAD_EVERY = 0.2   # [s] how often clients are told the converter's full-scale counts, while there is news
    BATCH_SECONDS = 0.002   # the stream is published in blocks of about this long (the latency a client sees, and no less)
    MIN_BATCH = 1024        # ... but not smaller than this many samples
    MAX_WAIT = 0.01         # a block that has not filled by then is published as it is
    MAX_SUBSCRIPTION_BYTES = 128     # a subscription on the RX socket is a topic: a device id, with "shm:" before it
    SUBSCRIPTIONS_PER_POLL = 1000    # subscribe/unsubscribe messages taken in between reads of the device
