"""Tuning values of `pysdrlib.base`, a class a module (docs/contributing.md, Settings)"""

class device:
    READ_SLICE = 0.1         # seconds a read or write waits at a time, between checks on the stream (stalls, stop_rx, stop_tx)
    ALIGNED_BLOCK = 1 << 16  # the most samples a read of several channels takes of one before turning to the next

class lifetime:
    CLOSE_ON_SIGNAL = 10.0   # seconds closing may take after a signal, before the process ends anyway

class tx:
    CHUNK = 16384            # samples a multi-channel write queues per channel at a time (so no channel's queue starves another)
    STALL = 1.0              # seconds a write's queue may take nothing before it is stalled, for a device with no `stall_timeout`
    BLOCK = 1 << 17          # the most samples a transmit queue may take in one piece (a remote device's blocks)

class io:
    BUSY_SECONDS = 1.0       # how long `retry_busy` waits for another process to let go of a file

class gain:
    NFFT = 1024              # bins of the spectra `find_gain(goal="snr")` measures the noise floor and distortion in
    LADDER = 7               # gains `find_gain(goal="snr")` measures the noise floor at, from the least to the ceiling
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

class station:
    GAIN_SLACK = 0.05        # dB two gains may differ and still be the same one (a level calibration's point)
