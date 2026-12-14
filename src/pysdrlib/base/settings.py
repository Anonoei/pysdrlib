"""Tuning values of `pysdrlib.base`, a class a module (docs/contributing.md, Settings)"""

class device:
    READ_SLICE = 0.1         # seconds a read or write waits at a time, between checks on the stream (stalls, stop_rx, stop_tx)
    SKIP_BLOCK = 1 << 16     # the most a read takes at once while skipping to the discard point (after a flush)
    PROGRESS_BLOCK = 1 << 18  # the most a `read(progress=)` takes at once
    ALIGNED_BLOCK = 1 << 16  # the most samples a read of several channels takes of one before turning to the next

class lo:
    AUTO_FRACTION = 0.6      # `set_rx_lo_offset("auto")`: the LO this much of the sample rate off the centre, outside the band it receives


class sweep:
    STEP_DB = 3.0            # `sweep(keep=)`: the gain a tile that clips steps down by, and a step up tries
    UP_EVERY = 8             # tiles between tries at a higher gain, where the signal may have gone down
    MAX_STEPS = 8            # most steps down for one tile
    BLOCK = 65536            # `sweep(reduce=)`: the samples of a tile a block has, unless `block` says


class native:
    OVERLOAD_WARN = 0.001    # the share of a DDC's input at full scale from which a stream warns of an overloaded converter
    DDC_BANDWIDTH = 0.8      # the share of a DDC's rate out that is passband (flat): its default
    DDC_REJECTION = 100.0    # dB: how far down its stopband is, by default
    OFFSET_USABLE = 0.4      # the share of the hardware's rate either side of its centre `set_rx_offset` may move a stream's edge to
    AT_ONCE_MOST = 2.0       # an LO offset takes a hardware rate up to this many times the one it needs, to not stop the stream
    CALIBRATE_MIN = 2.0      # seconds ahead a start by the computer's clock must be for the radio to be started once to time it
    CALIBRATE_TIMEOUT = 1.0  # seconds that start waits for samples
    START_LATENCY_MAX = 1.0  # seconds: the longest a start is taken to take to its first sample (a longer one is not learned)
    DDC_MIN_RATE = 1000.0    # S/s: the lowest rate a DDC makes (below it a block of its output takes longer than a read waits)

class lifetime:
    CLOSE_ON_SIGNAL = 10.0   # seconds closing may take after a signal, before the process ends anyway

class tx:
    CHUNK = 16384            # samples a multi-channel write queues per channel at a time (so no channel's queue starves another)
    STALL = 1.0              # seconds a write's queue may take nothing before it is stalled, for a device with no `stall_timeout`
    CAL_SPAN = 100e6         # Hz a transmit frequency may move from the one calibrated at before `tx_quality="clean"` calibrates again
    BLOCK = 1 << 17          # the most samples a transmit queue may take in one piece (a remote device's blocks)

class track:
    LOOK = 65536             # samples at the end of each read the floor is taken from, and the stretches clipping is judged in
    COUNT = 65536            # find_gain's default `count`: given with `seconds`, it is a mistake
    BACKOFF_DB = 6.0         # how far below a gain that clipped the gain stays, until a retune or a floor move
    LEAST = 4096             # fewer than this in a read: no floor from it (clipping is still looked for)
    MOST = 1 << 21           # the longest look a search takes for `set_rx_gain_mode(seconds=)` (its last is 4 times it)
    FLOOR_EVERY = 0.1        # seconds between looks at the floor (a spectrum of each read would not keep up at 10 MS/s)
    MAX_CLIP = 1e-4          # a read with more of its samples clipping is searched again at once (gain.MAX_CLIP, find_gain's own)
    CLIP_HOLD = 0.5          # seconds between searches for clipping (a burst that clips every read doesn't make it hunt)
    DRIFT_DB = 6.0           # dB the floor may move from where it was after a search before it counts as changed
    HOLD = 2.0               # seconds it must stay moved before the gain is searched again
    MIN_INTERVAL = 5.0       # seconds at least between searches for a moved floor

class stimulus:
    LEAD_TIMED = 0.02        # seconds the receiver runs before the burst leaves, on a radio that times both starts
    LEAD_UNTIMED = 0.05      # ... on one that doesn't (the start of the burst has to land inside what is received)
    START_IN = 0.05          # seconds ahead of the radio's clock that a timed receive starts
    ATTEMPTS = 3             # tries at a timed stimulus, each starting twice as far ahead, where the host was too busy to write the burst in time
    WRITE_BY = 0.005         # seconds before its start that the burst must be on its way to the radio
    PAD = 0.01               # seconds of receive after the burst and the tail asked for

class usb:
    # bytes a second each USB speed (Mbit/s) carries in bulk transfers, in practice: well under its signalling rate
    # (USB 2.0 high speed: 20 MS/s of 8-bit I/Q, 40 MB/s, is about its most)
    CARRIES = {1.5: 0.1e6, 12: 1.0e6, 480: 40e6, 5000: 380e6, 10000: 760e6, 20000: 1.5e9}

class io:
    BUSY_SECONDS = 1.0       # how long `retry_busy` waits for another process to let go of a file

class gain:
    NFFT = 1024              # bins of the spectra `find_gain(goal="snr")` measures the noise floor and distortion in
    BLOCK = 256              # samples of the blocks a read's quiet stretches are picked from (`gain.quiet_frames`)
    QUIET_BLOCKS = 8         # the quiet level is the power of this quietest block
    QUIET_FRAMES = 8         # frames of NFFT a spectrum of the quiet wants (a read of under twice as many is used whole)
    QUIET_DB = 1.5           # blocks this far over it are quiet: a steady signal's all but are, a burst's are not
    CLUSTER = 8              # this many samples clipping within CLUSTER_SPAN are a burst clipping, whatever share of a look
    CLUSTER_SPAN = 64
    BURST_DB = 6.0           # a loudest block this far over the quiet: the signal comes and goes (`find_gain(goal="snr")`)
    TORN_DB = 6.0            # a floor this far lower at a higher gain, or ...
    TORN_RISE_DB = 10.0      # ... this far more risen than the gain: bursts longer than a look (a front end near its limit raises its floor by more than the gain: less)
    BURST_SECONDS = 0.25     # ... and `find_gain(goal="snr")` then looks this long at a time
    BURST_MOST = 1 << 22     # ... of at most this many samples
    BURST_HEADROOM_DB = 6.0  # ... and the gain stays this far under the highest that didn't clip, for a stronger one
    LADDER = 7               # gains `find_gain(goal="snr")` measures the noise floor at, from the least to the ceiling
    LINE_DB = 10.0           # how far a bin stands over its band's median to be a line (`find_gain(signal=, empty=)`'s spur test)
    STEP_DB = 6.0            # the least gain step its distortion test compares across (linear: 6 dB; third-order: 18)
    MAX_BACKOFF_DB = 12.0    # how far below the knee (or the ceiling) distortion may push the gain (two steps)
    PLATEAU_DB = 1.0         # the strongest signals within this of their best SNR (fitted over the gains measured): at their plateau
    COMPRESS_DB = 1.0        # strong signals growing this much less than a gain step (and their scatter): the front end compresses
    MAX_SLOPE = 0.5          # how steeply noise after the gain may rise with it (dB/dB) in noise_knee's fit: a B210's is 0.3, and
                             # given more, a band one signal fills (its floor rising 0.85-0.95 dB/dB) fits far off the knee
    DC_HINT_DB = 10.0        # DC this far over the floor: find_gain(goal="snr") suggests dc_correction (gain doesn't remove it)
    SPUR_RISE = 0.3          # a bin over the floor that grows less than this share of the gain: a spur of the radio's own
    SPLITS = 12              # splits of the gain chosen between the stages that are compared (radios with several stages)
    SPLIT_TOL_DB = 0.5       # how close to the quietest split another may be and win by having less gain in front
    SPLIT_TRUST_DB = 6.0     # how far from its nominal gain a split's strong signals may show it before they are not believed

class latency:
    RX_AHEAD = 1.0           # seconds ahead of now that `measure_tx_rx_latency`'s receive stream starts (a timed start wants a second)
    TX_AFTER = 0.5           # ... and that the burst leaves after the receive stream starts
    TRAIL = 0.3              # seconds read past the burst
    PEAK_RATIO = 8.0         # how far above the correlation's median the burst's peak must stand for it to be found
    BURST_AMPLITUDE = 0.5    # of full scale, per I and Q: the burst's level (the transmit gain is the caller's)

class station:
    GAIN_SLACK = 0.05        # dB two gains may differ and still be the same one (a level calibration's point)

class events:
    KEEP = 100          # the events `Device.events` keeps (the newest)
    OVERLOAD = 0.001    # the share of a block's samples at full scale that is an "overload" event
    TX_CHECK = 0.25     # seconds between reading the transmit counts for "underrun" events (a message to a remote server), while someone listens
    TRIGGER_CHECK = 0.25  # seconds the least between asking the radio about its locks for a reason (a stream start, a setting changed, a loss)
    LOCK_CHECK = 2.0    # seconds between asking a radio whether it is locked, on a timer: only while a listener wants lock events (`Device.on_event`)
