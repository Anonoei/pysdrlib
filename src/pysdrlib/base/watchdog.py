import threading
import time
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class StreamStats:
    """What a receive stream has done since `start_rx`"""
    samples: int                # delivered by the device
    dropped: int                # discarded because `get_samples` was not called often enough
    missing: int                # the device should have delivered these but did not (estimated from the sample rate)
    stalls: int                 # times the device stopped delivering
    age: Optional[float]        # seconds since the device last delivered, or None when not receiving

@dataclass(frozen=True)
class Report:
    """What `Watchdog.poll` found since the last poll"""
    stalled: bool       # delivering has stopped (and not resumed)
    new_stall: bool     # ... and this is the first poll to see it
    missing: int        # samples the device failed to deliver in the window just closed
    shortfall_start: bool   # ... and the previous window was not short: a new episode, worth one warning

QUIET = Report(False, False, 0, False)   # nothing to tell (one, so a read that finds all well makes none)


class Watchdog:
    """Notices when a device's sample stream stops, or delivers fewer samples than its rate requires.

    It learns about the stream one of two ways: a Python streaming thread calls `feed(n)` with every chunk,
    or (native devices, whose streaming thread never touches Python) the consumer passes the driver's own
    counters to `observe()` before it `poll()`s. Nothing runs in the background, so a stall is noticed the
    next time the consumer looks.

    - stalled: no samples for `stall_timeout` seconds (from `start`, if none ever arrive). Set it to None
      to disable the watchdog.
    - missing: over each window of at least `window` seconds, samples received fall short of
      `rate * elapsed` by more than `tolerance` of it, beyond two chunks of slack (chunks arrive whole). A smaller
      loss shows too (more than `step` of the window, and the same beyond the chunks of slack) when it is a step:
      the window before it and the one after it are not short, yet what came in since is still short of the rate
      (a host that was late catches up; a transfer the radio lost does not). A stream that is slow all the time
      (a clock a few percent off) is not a step.
    """
    def __init__(self, stall_timeout=1.0, tolerance=0.1, window=0.25, clock=time.monotonic, step=0.02):
        self.stall_timeout = stall_timeout
        self.tolerance = tolerance
        self.step = step
        self.window = window
        self._clock = clock
        self._lock = threading.Lock()
        self.start(0)
        self.stop()

    def start(self, rate, delay=0.0):
        """Begin watching a stream of `rate` samples per second, whose first is `delay` seconds from now"""
        with self._lock:
            now = self._clock()
            self._running = True
            self._rate = rate
            self._last = self._not_before = now + delay
            self._samples = self._stalls = self._missing = 0
            self._stalled = self._short = False
            self._max_chunk = 0
            self._win_t, self._win_n = None, 0   # opened by the first chunk
            self._was_small = False
            self._cand = None                    # a step's window (shortfall, time, count) until the next window says
            self._held = 0
            self._changed = float("-inf")        # when the stream was last reconfigured: chunks from before don't count

    def stop(self):
        with self._lock:
            self._running = False

    def set_rate(self, rate):
        """The stream's rate changed: judge it by the new rate from now on"""
        with self._lock:
            if rate == self._rate:
                return   # (set again and again, it must not keep a dead stream from being judged)
            self._rate = rate
            stalled = self._stalled
            self._restart_judging()
            self._stalled = stalled   # until something arrives

    def hold(self):
        """The stream is being reconfigured (it may pause): judge nothing until `release`"""
        with self._lock:
            self._held += 1

    def release(self):
        """End a `hold`: judged from what arrives from now on"""
        with self._lock:
            self._held = max(0, self._held - 1)
            self._restart_judging()

    def _restart_judging(self):
        self._changed = self._clock()
        self._last = max(self._changed, self._not_before)   # (a timed start not yet due stays so)
        self._stalled = False
        self._win_t, self._win_n = None, 0
        self._cand = None

    def feed(self, n):
        """`n` samples arrived (called from the driver's thread)"""
        with self._lock:
            now = self._clock()
            self._samples += n
            self._last = now
            self._max_chunk = max(self._max_chunk, n)
            if self._win_t is None:
                self._win_t, self._win_n = now, self._samples   # the first chunk marks time zero

    def observe(self, samples, age, max_chunk):
        """The driver's counters, in place of `feed`: `samples` delivered since `start`, `age` seconds since
        the latest chunk arrived (None if none has), `max_chunk` samples in the largest one"""
        with self._lock:
            if self._running:
                self._observe(samples, age, max_chunk, self._clock())

    def _observe(self, samples, age, max_chunk, now):
        self._samples = samples
        self._max_chunk = max_chunk
        if age is not None:
            arrived = now - age
            self._last = max(arrived, self._changed)
            if self._win_t is None and arrived >= self._changed:   # the latest chunk is a point whose time and running count are both known
                self._win_t, self._win_n = self._last, samples

    def check(self, samples, age, max_chunk) -> Report:
        """`observe` then `poll` in one: what a reader calls with each read's counters"""
        with self._lock:
            if not self._running:
                return QUIET
            now = self._clock()
            self._observe(samples, age, max_chunk, now)
            return self._poll(now)

    def poll(self) -> Report:
        with self._lock:
            return self._poll(self._clock()) if self._running else QUIET

    def _poll(self, now) -> Report:
        if self.stall_timeout is None or self._held:
            return QUIET
        stalled = now - self._last > self.stall_timeout
        new_stall = stalled and not self._stalled
        self._stalls += new_stall
        if self._stalled and not stalled:   # resumed: the gap is not a rate shortfall
            self._win_t, self._win_n = None, 0
            self._cand = None
        self._stalled = stalled
        missing = start = 0
        if not stalled and self._win_t is not None and now - self._win_t >= self.window:
            expected = self._rate * (now - self._win_t)
            short = expected - (self._samples - self._win_n) - 2 * self._max_chunk
            small = short > self.step * expected
            if short > self.tolerance * expected:
                missing = int(short)
                self._cand = None
            elif self._cand is not None:   # the window after a short one: the loss is a step if it has not been made up
                lost, since_t, since_n = self._cand
                self._cand = None
                if not small:
                    left = self._rate * (now - since_t) - (self._samples - since_n) - 2 * self._max_chunk
                    if left > 0.7 * lost:
                        missing = int(lost)
            elif small and not (self._short or self._was_small):   # a window short after one that was not: maybe a step
                self._cand = (short, self._win_t, self._win_n)
            if missing:
                self._missing += missing
                start = not self._short
            self._short, self._was_small = missing > 0, small
            self._win_t, self._win_n = now, self._samples
        if not (stalled or new_stall or missing):
            return QUIET
        return Report(stalled, new_stall, missing, bool(start))

    def stats(self, dropped=0) -> StreamStats:
        """Snapshot; `dropped` is the consumer-side drop count, which the watchdog cannot see"""
        with self._lock:
            age = self._clock() - self._last if self._running else None
            return StreamStats(self._samples, dropped, self._missing, self._stalls, age)
