"""What a `Device` keeps of its receive stream (`RxState`): where each channel is in it, the samples to be skipped, the
settings changed along it, the radio's timestamps, and from those each block's `RxMeta`. Its methods are the only way
the state changes. A device that receives over several threads (a relay's upstream) holds its own lock around them;
changes and stamps may be added from another thread while a block is described"""
import dataclasses

import numpy as np

from .stream import Event, RxMeta, sample_time


class SampleQueue:
    """The queue of a device that hands over samples through `_get_samples` (one with its own queue, as a native one,
    leaves it empty). index: the stream index of its first sample"""
    def __init__(self):
        self.samples = np.empty(0, dtype=np.complex64)
        self.index = 0

    def __len__(self):
        return len(self.samples)

    @property
    def end(self):
        """The index the next sample to arrive gets"""
        return self.index + len(self.samples)

    def append(self, x):
        if len(x):
            self.samples = np.concatenate((self.samples, x)) if len(self.samples) else x

    def take(self, count):
        """(up to `count` samples, index of the first)"""
        x, index = self.samples[:count], self.index
        self.samples = self.samples[count:]
        self.index += len(x)
        return x, index

    def skip(self, more=0):
        """Discard what is queued, and `more` samples that follow it; returns how many"""
        n = len(self.samples) + more
        self.index += n
        self.samples = np.empty(0, dtype=np.complex64)
        return n

class RxState:
    def __init__(self):
        self.reset()

    def reset(self):
        """Start of a receive stream: indices from 0, no pending changes"""
        self.queue = SampleQueue()
        self.discard = 0     # samples before this index are skipped (flush=True)
        self._next = {}      # channel -> index the next sample returned should have (0 at first)
        self.events = []     # (index, kind, value, channel) setting changes not yet past
        self._passed = set()   # of those, the ones a flush skipped past: not reported as events
        self.stamps = []     # (index, seconds, channel): how the radio's clock reads, not yet past
        self._now = {}       # (kind, channel) -> value at the last block's start
        self._stamp = {}     # channel -> (index, seconds): the stamp in effect there
        self._ends = {}      # channel -> index after the last block returned (changes before it are reported)
        self._dc = {}
        self._clock = {}     # channel -> [rate, t0, last time]: the stream's time of sample 0, smoothed

    # --- where the stream is --- #
    def expected(self, channel, default=0):
        """The index the next sample returned should have"""
        return self._next.get(channel, default)

    def handed_out(self, channel, index):
        """Samples up to `index` were returned (or skipped): the next block follows on from there"""
        self._next[channel] = index

    def discard_before(self, index):
        """Skip what comes before `index` (a flush, or settling): not reported as lost. The changes noted so far that
        it reaches are skipped past with it (one noted afterwards, at the same index, is not)"""
        self._passed.update(change for change in tuple(self.events) if change[0] <= index)
        self.discard = max(self.discard, index)

    def accept(self, out, got, n, index, channel, skip_to, gaps):
        """Account for `n` samples from `index` just written to `out[got:]`: drop those to be skipped (moving the rest
        down), and note samples lost before them in `gaps`. Returns (samples kept, index of the first, how many were
        discarded)"""
        expect, discarded = self._next.get(channel, 0), 0
        floor = max(self.discard, skip_to)
        if floor > expect:                     # samples a flush skipped on purpose are not a gap
            discarded = max(0, min(index, floor) - expect)
            expect += discarded
        if index < floor:                      # ... nor are the ones still settling
            cut = min(n, floor - index)
            discarded += cut
            if cut < n:
                out[got:got + n - cut] = out[got + cut:got + n]
            index, n = index + cut, n - cut
            expect = max(expect, index)
            if n == 0:
                self._next[channel] = index
                return 0, index, discarded
        if index > expect:
            gaps.append((got, index - expect))
        self._next[channel] = index + n
        return n, index, discarded

    # --- changes along it --- #
    def record(self, index, kind, value, channel):
        """A setting changed at stream index `index`"""
        self.events.append((index, kind, value, channel))

    def stamp(self, index, seconds, channel):
        """The radio's clock read `seconds` at stream index `index`"""
        self.stamps.append((index, seconds, channel))

    def starts_at(self, kind, channel, value):
        """What is in effect on `channel` where the stream starts"""
        self._now[(kind, channel)] = value

    def seed(self, kind, channel, value):
        """What was in effect before a change about to be recorded, where nothing says yet"""
        self._now.setdefault((kind, channel), value)

    def value(self, kind, channel, default=None):
        """The value in effect at the last block's start"""
        return self._now.get((kind, channel), default)

    def stamp_in_effect(self, channel):
        """(index, seconds) of the radio's clock stamp the last block's time came from, or None"""
        return self._stamp.get(channel)

    def take_changes(self):
        """(changes, stamps) recorded since they were last taken or reported by a block, and forget them: for a relaying
        server, which reads without `RxMeta`"""
        events, self.events = self.events, []
        self._passed.clear()
        stamps, self.stamps = self.stamps, []
        return events, stamps

    def forget_stamps(self):
        """The timestamps taken so far counted samples at another rate: extrapolating from them would be wrong"""
        for stamp in tuple(self.stamps):
            if stamp in self.stamps:
                self.stamps.remove(stamp)
        self._stamp.clear()

    def settled_after(self, index, channels, settle):
        """The later of `index` and `settle` samples after the last change of a setting of any of `channels`"""
        for at, _, _, ch in tuple(self.events):
            if ch in channels:
                index = max(index, at + settle)
        return index

    # --- a block --- #
    def meta(self, first, count, channel, gaps, discarded, *, position, rate, freq):
        """The `RxMeta` of a block of `count` samples from index `first`. position: () -> (index the next sample to
        arrive gets, seconds since the last delivery or None); rate, freq: what the device is set to, where the stream
        doesn't say"""
        events, stamp = [], None
        before = self._ends.get(channel, 0)          # where the last block returned ended: changes before it were reported
        end = first + count + (sum(n for at, n in gaps if at > 0) if gaps else 0)
        # (a copy, and only what is past is taken out: another thread may be noting a change meanwhile)
        for change in tuple(self.events):
            index, kind, value, ch = change
            if ch != channel:                           # another channel's: its own reads report it
                continue
            if index <= first:
                self._now[(kind, ch)] = value           # in effect at the block's start
                # at its first sample (or in a gap before it), not yet reported. A change a flush skipped past isn't
                # one: the whole block is at the new setting, as RxMeta says
                if index >= before and count and change not in self._passed:
                    events.append(Event(0, kind, value, ch))
                self._passed.discard(change)
                self.events.remove(change)
            elif index < end:
                events.append(Event(offset_of(index, first, gaps, count), kind, value, ch))
        for entry in tuple(self.stamps):
            index, seconds, ch = entry
            if ch != channel:
                continue
            if index <= first:
                self._stamp[ch] = (index, seconds)
                self.stamps.remove(entry)
            elif index < end:
                stamp = stamp or (index, seconds)
        if count:
            self._ends[channel] = end
        total, age = position()
        when = self._time(channel, rate, sample_time(rate, total, age, first), first)
        now_rate = self._now.get(("rate", channel), rate)
        stamp = self._stamp.get(channel) or stamp
        hw_time = stamp[1] + (first - stamp[0]) / now_rate if stamp and now_rate else None
        return RxMeta(index=first, count=count, channel=channel,
                      freq=self._now.get(("freq", channel), freq), rate=now_rate,
                      gaps=tuple(gaps), discarded=discarded, time=when,
                      events=tuple(events), hw_time=hw_time)

    def _time(self, channel, rate, estimate, index):
        """Time of sample `index`. Each delivery estimate is jittery (by a block or more, worse on coarse clocks), so
        it only nudges the stream's start time (t0), and the time is t0 + index / rate: consecutive blocks are
        spaced by their samples, never out of order. t0 follows the clock slowly, so a rate that is not exactly
        nominal still can't drift far from the wall clock"""
        if estimate is None or not rate:
            return estimate
        t0 = estimate - index / rate
        clock = self._clock.get(channel)
        if clock is None or clock[0] != rate or abs(clock[1] - t0) > 1.0:   # first block, a retune, or a jump
            clock = self._clock[channel] = [rate, t0, -float("inf") if clock is None else clock[2]]
        else:
            clock[1] += 0.05 * (t0 - clock[1])
        clock[2] = max(clock[2], clock[1] + index / rate)
        return clock[2]

    def remove_dc(self, out, channel, rate):
        """Take the DC offset (a slow running mean) out of a block, in place"""
        mean = complex(out.mean())
        prev = self._dc.get(channel)
        tau = 0.1 * (rate or 1.0)   # ~100 ms time constant
        a = min(1.0, len(out) / tau)
        dc = mean if prev is None else prev + a * (mean - prev)
        self._dc[channel] = dc
        out -= np.complex64(dc)

# --- lining channels up --- #
def joined(m, more):
    """The RxMeta of a block (`m`, None: nothing yet) with the block read after it (`more`) added at its end"""
    if m is None:
        return more
    gaps = m.gaps + tuple((at + m.count, n) for at, n in more.gaps)
    events = m.events + tuple(dataclasses.replace(e, offset=e.offset + m.count) for e in more.events)
    return dataclasses.replace(m, count=m.count + more.count, gaps=gaps, events=events,
                               discarded=m.discarded + more.discarded, overload=_overload_of(m, more),
                               ref_locked=_both(m.ref_locked, more.ref_locked))

def _both(a, b):
    """Whether a lock held through two blocks: False if either lost it, None if neither was known"""
    if a is False or b is False:
        return False
    return None if a is None and b is None else True

def _overload_of(m, more):
    """The `overload` of two blocks as one: by their lengths (None: neither counted any)"""
    seen = [(b.overload, b.count) for b in (m, more) if b.overload is not None]
    total = sum(n for _, n in seen)
    return sum(share * n for share, n in seen) / total if total else None

def offset_of(index, first, gaps, count):
    """The offset in a block (starting at stream index `first`, with these RxMeta gaps) of its first sample at stream
    index `index` or later (`count`: it has none)"""
    lost = 0
    for at, n in gaps:
        if at <= 0:
            continue
        if index < first + at + lost:
            break
        if index < first + at + lost + n:   # lost: from the sample after the gap
            return at
        lost += n
    return min(max(index - first - lost, 0), count)

def realigned(m, early, tail):
    """The RxMeta of a block with its first `early` samples (of the `m.count`) taken off, and the `early` samples that
    follow it (`tail`: their RxMeta) added at its end"""
    kept = m.count - early
    if not kept:   # nothing of it is left: what follows, after everything lost and skipped on the way
        lead = sum(n for _, n in m.gaps)
        return dataclasses.replace(tail, discarded=m.discarded + early + tail.discarded,
                                   gaps=(((0, lead),) if lead else ()) + tail.gaps)
    index = m.index_at(early)
    lead = sum(n for at, n in m.gaps if at <= early)
    gaps = ((0, lead),) if lead else ()
    gaps += tuple((at - early, n) for at, n in m.gaps if at > early)
    gaps += tuple((at + kept, n) for at, n in tail.gaps)
    now = {"freq": m.freq, "rate": m.rate}
    now.update((e.kind, e.value) for e in m.events if e.offset <= early and e.kind in now)
    events = tuple(dataclasses.replace(e, offset=e.offset - early) for e in m.events if e.offset >= early)
    events += tuple(dataclasses.replace(e, offset=e.offset + kept) for e in tail.events)
    later = (index - m.index) / m.rate if m.rate else 0.0
    return RxMeta(index=index, count=m.count, channel=m.channel, freq=now["freq"], rate=now["rate"], gaps=gaps,
                  discarded=m.discarded + early + tail.discarded, events=events, ref_locked=_both(m.ref_locked, tail.ref_locked),
                  time=None if m.time is None else m.time + later,
                  hw_time=None if m.hw_time is None else m.hw_time + later,
                  overload=_overload_of(dataclasses.replace(m, count=kept), dataclasses.replace(tail, count=early)))
