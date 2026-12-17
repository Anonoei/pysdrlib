"""What came with a block of samples (`Device.read(..., meta=True)`), the stream object (`Device.stream`), and how the
samples were received (`Device.get_rx_context`: what a recording keeps of the receive chain)

    with sdr.stream(65536, meta=True) as s:        # starts receiving, stops (and flushes) on exit
        for x, m in s:
            if m.dropped: ...                      # samples were lost before or inside this block (m.gaps)
            if m.events: ...                       # the frequency / rate / gain changed inside it (m.events)
"""
import collections
import dataclasses
import math
import time
from dataclasses import dataclass, field, replace
from typing import Optional

import numpy as np

from .. import err


@dataclass(frozen=True)
class Event:
    """A setting that changed while receiving. offset: first sample of the block it applies to (it may still
    be settling for `Capabilities.retune_settle` seconds after); kind: "freq", "rate", "gain", "bandwidth"..."""
    offset: int
    kind: str
    value: object
    channel: int = 0

# What `RxMeta.events` carries (a setting that changed inside a block, a remote device's link made again): `Device.on_event` hears
# these too, as `RxEvent`s of the same kinds; a program that reads them from the blocks lists the other kinds in `kinds=`
SETTING_KINDS = frozenset({"freq", "rate", "gain", "bandwidth", "antenna", "reconnect",
                           "ppm", "clock", "gain_mode", "headroom_db", "lo_offset"})   # (and "set:<name>" of each of a radio's settings)

@dataclass(frozen=True)
class RxEvent:
    """Something a receive stream (or a group of them) reported: `Device.on_event`, `Device.events`.
    kind: "loss", "overload", "stall", "unlocked", "locked", a setting that changed inside the block (`RxMeta.events`: "freq", "rate", "gain", ...; `value` is the new setting), and a group's "misaligned" (`RxGroup`); channel, index: where in
    the stream (the first sample of the block it was found in); missing: samples lost ("loss": one event for each gap, `index` the first sample after it and `value` its offset in the block); value: the share of the block's
    samples at full scale ("overload"), or the seconds a block was off the first radio's ("misaligned"); detail: the reason
    in words (a stall's, which lock); hw_time / time: the radio's clock and `time.monotonic()` at the block; radio: which
    radio of a group (None: a lone device's)"""
    kind: str
    channel: int
    index: int
    missing: int = 0
    value: Optional[float] = None
    detail: str = ""
    hw_time: Optional[float] = None
    time: Optional[float] = None
    radio: Optional[int] = None

@dataclass(frozen=True)
class RxContext:
    """How one receive channel's samples came to be: what a recording keeps so a reader can place them over the air
    (`Device.get_rx_context`; SigMF stores it as `pysdrlib:rx`, see `pysdrlib.file.sigmf`)

    freq: the centre frequency over the air [Hz] (through `chain`); rate: the sample rate [Hz]. chain: the `caps.Chain`
    between the radio and the air (None: nothing), whose `invert` says the spectrum arrives mirrored: the samples are
    left as the radio gives them, so a reader conjugates them. ppm: the reference correction applied while tuning
    (`set_freq_correction`); ppm_accuracy: how well the reference is known after it [ppm, a standard error; None: not
    known] (with the chain's `lo_accuracy`, what a frequency read off these samples is worth); clock_source: the
    reference selected (None: never set, the radio's own); level_offset: dB to add to a level in dBFS (full scale: |x| = 1
    in the complex64 samples) for dBm at the antenna port (`Device.set_level_calibration`), and level_accuracy its
    standard error [dB]; both None when not known: never calibrated, or the gains or frequency have moved off what the
    calibration was made at; gains: {stage: dB} as last set; port: the antenna port; hw: which radio (its driver's name, and the serial where known); undone: the
    samples were conjugated after the radio (by whoever wrote them), so the chain's inversion is already put right
    """
    freq: Optional[float] = None
    rate: Optional[float] = None
    chain: Optional[object] = None
    ppm: float = 0.0
    ppm_accuracy: Optional[float] = None
    clock_source: Optional[str] = None
    gains: dict = field(default_factory=dict)
    level_offset: Optional[float] = None
    level_accuracy: Optional[float] = None
    port: Optional[str] = None
    hw: Optional[str] = None
    undone: bool = False

    @property
    def antenna_level_offset(self):
        """dB to add to a level in dBFS for dBm at the antenna: `level_offset` (the radio's connector) less the chain's gain
        there. `level_offset` itself with nothing between; None when that or the chain's gain isn't known"""
        if self.level_offset is None or self.chain is None:
            return self.level_offset
        gain = self.chain.gain_at(self.freq)
        return None if gain is None else self.level_offset - gain

    def freq_accuracy(self, freq):
        """What a frequency read off these samples at `freq` [Hz] over the air is worth: its standard error [Hz], from
        the reference's error (`ppm_accuracy`) at the radio's frequency and the chain's LO (`lo_accuracy`), None when
        either isn't known"""
        lo = self.chain is not None and bool(self.chain.lo)
        lo_accuracy = self.chain.lo_accuracy if lo else 0.0
        if self.ppm_accuracy is None or lo_accuracy is None:
            return None
        at_radio = abs(self.chain.to_if(freq)) if lo else abs(freq)
        return float(math.hypot(at_radio * self.ppm_accuracy * 1e-6, lo_accuracy))

    def level_dbm(self, dbfs):
        """A level in dBFS (full scale |x| = 1) as (dBm, where, accuracy [dB, a standard error, or None]): where is
        "antenna" (through a chain of known gain), "antenna port" (nothing between) or "connector" (the radio's: a chain
        of unknown gain between). None without a level calibration (`Device.set_level_calibration`)"""
        if self.level_offset is None:
            return None
        offset = self.antenna_level_offset
        if self.chain is None:
            where = "antenna port"
        elif offset is not None:
            where = "antenna"
        else:
            offset, where = self.level_offset, "connector"
        return float(dbfs) + offset, where, self.level_accuracy

    @property
    def inverted(self):
        """Whether these samples are mirrored: an LO above the signal, not yet put right (`undone`)"""
        return bool(self.chain is not None and self.chain.invert and not self.undone)

    def json(self):
        """Plain types only (numbers as float: a gain or frequency may arrive as a numpy scalar)"""
        num = lambda v: None if v is None else float(v)
        return {"freq": num(self.freq), "rate": num(self.rate), "chain": None if self.chain is None else self.chain.json(),
                "inverted": self.inverted, "ppm": float(self.ppm), "ppm_accuracy": num(self.ppm_accuracy),
                "clock_source": self.clock_source, "gains": {str(k): num(v) for k, v in self.gains.items()},
                "level_offset": num(self.level_offset), "level_accuracy": num(self.level_accuracy),
                "port": self.port, "hw": self.hw, "undone": self.undone}

    @classmethod
    def from_json(cls, obj):
        from .caps import chain_from_json
        c = obj.get("chain")
        return cls(freq=obj.get("freq"), rate=obj.get("rate"), chain=None if c is None else chain_from_json(c),
                   ppm=float(obj.get("ppm", 0.0) or 0.0), ppm_accuracy=obj.get("ppm_accuracy"), clock_source=obj.get("clock_source"),
                   gains=dict(obj.get("gains") or {}), level_offset=obj.get("level_offset"),
                   level_accuracy=obj.get("level_accuracy"), port=obj.get("port"), hw=obj.get("hw"),
                   undone=bool(obj.get("undone", False)))

_EPOCH_2000 = 946684800.0   # 2000-01-01 UTC: a radio clock below it counts from power-up, not a date

@dataclass(frozen=True)
class RxMeta:
    """index: position of the block's first sample in the stream (samples since start_rx, dropped ones counted)
    gaps: (offset in the block, samples missing just before it), for every place samples were lost
    discarded: samples skipped on purpose (settling after a retune with flush=True) before this block
    time: time.monotonic() at which the first sample was received (estimated from the deliveries, smoothed so it never goes backwards), or None
    freq / rate: what the device was set to for the first sample; events: changes inside the block, each reported once
    (offset 0: at the first sample, or in a gap just before it; a change a flush skipped past is not an event, the
    whole block being at the new setting, while one made after a flush is; a gain's change with a flush is one, just past it)
    overload: with a software DDC (or the RX-888's own), the share of its input at full scale since the previous read of the
    channel, which its output can't show: a strong signal outside the band it keeps still overloads the converter, and the
    distortion lands inside. None: no DDC, the samples are the input (`gain.clip_fraction`), or the first block after a
    change made with flush. A remote device's is the server's count, sent a few times a second
    hw_time: the radio's own clock at the first sample (seconds; UHD's device time, a replayed recording's time), for
    devices that timestamp their samples; None otherwise. Unlike `time` it has no host jitter, and two radios
    sharing a clock reference and a time (GPS, PPS) agree on it

    `index` is the absolute position in the stream, across gaps: sample `k` of the block is stream sample
    `index_at(k)` = `index + k + sum(n for at, n in gaps if 0 < at <= k)` (a gap at offset 0 is already in `index`). The next block's
    `index` is `index + count + sum(n for at, n in gaps if at > 0)`, plus its own `discarded` and its own gap at
    offset 0. So a block can be stamped with its position and time straight from `index` and `time`/`hw_time`.
    """
    index: int
    count: int
    freq: float
    rate: float
    channel: int = 0
    gaps: tuple = ()
    discarded: int = 0
    time: Optional[float] = None
    events: tuple = ()
    hw_time: Optional[float] = None
    gain_db: Optional[float] = None   # the total gain the block was received at, where the reader says (`sweep`)
    gain_start_db: Optional[float] = None   # the total gain at the block's first sample, as the reads followed it (every block read with meta; None: no gain, or a block built elsewhere)
    gain_end_db: Optional[float] = None   # `read(at_gain=)`: the total gain the block was received at, at its end (`gain_db` is then the gain it was put on)
    ref_locked: Optional[bool] = None  # the reference clock was locked when the block was read, as the radio last said (checked every `settings.events.LOCK_CHECK` s; False: part of the block may be off frequency; None: not known, or not asked: a remote device asks only while someone listens, `on_event`)
    overload: Optional[float] = None  # the share of the converter's samples at full scale since the last read, where a DDC took them (see below)
    clip: Optional[float] = None  # the share of this block's samples at full scale (`gain.clip_fraction`), where the reader counted it (`sweep(like=)`); not `overload`, which is the converter's, ahead of a DDC
    context: Optional[RxContext] = None  # `Device.stream(context=True)`: how samples are received, as of when the block was read, on the first block and one with a setting that changed (see `RxStream`)
    heard: tuple = ()  # what `Device.stream(heard=kinds)` heard of those kinds since the last block: `RxEvent`s, `index` the stream's (see `RxStream`)

    @property
    def dropped(self):
        """Samples lost in or just before this block"""
        return sum(n for _, n in self.gaps)

    @property
    def next_index(self) -> int:
        """The stream index just after this block: where the next one starts when nothing is lost or discarded first"""
        return self.index + self.count + sum(n for at, n in self.gaps if at > 0)

    def index_at(self, k: int) -> int:
        """The stream index of the block's sample `k` (0 <= k < count; negative counts from the end, as for a list),
        counting the samples lost before it inside the block"""
        if not -self.count <= k < self.count:
            raise IndexError(f"sample {k} of a block of {self.count}")
        k %= self.count
        return self.index + k + sum(n for at, n in self.gaps if 0 < at <= k)

    @classmethod
    def join(cls, parts) -> "RxMeta":
        """The meta of blocks read one after another as one block (`parts`: their `RxMeta`s, in order, of one channel): what a
        program that reads a long block in pieces, showing each as it comes, has to give for the whole. Counts add up; a
        gap, or an event, keeps its place (shifted by the pieces before it); samples missing between two pieces (one
        that doesn't start where the last ended) are a gap at the start of the second; overload is the highest, and a lock
        lost in any piece is lost. The gain at its end is the last piece's, the rest the first piece's: where the block begins"""
        parts = list(parts)
        if not parts:
            raise err.InvalidValue("RxMeta.join: no blocks")
        if len({m.channel for m in parts}) != 1:
            raise err.InvalidValue("RxMeta.join: blocks of one channel")
        gaps, events, at = [], [], 0
        for i, m in enumerate(parts):
            if i:
                lost = m.index - parts[i - 1].next_index - sum(n for g, n in m.gaps if g == 0)   # (a gap at 0 is in `index`)
                if lost > 0:
                    gaps.append((at, lost))
            gaps += [(at + g, n) for g, n in m.gaps]
            events += [replace(e, offset=e.offset + at) for e in m.events]
            at += m.count
        over = [m.overload for m in parts if m.overload is not None]
        locks = [m.ref_locked for m in parts if m.ref_locked is not None]
        counted = [m for m in parts if m.clip is not None]
        clip = sum(m.clip * m.count for m in counted) / sum(m.count for m in counted) if counted and sum(m.count for m in counted) else None
        return replace(parts[0], count=at, gaps=tuple(gaps), events=tuple(events), overload=max(over) if over else None, clip=clip,
                       ref_locked=None if not locks else all(locks), gain_end_db=parts[-1].gain_end_db)

    def follows(self, prev: "RxMeta") -> bool:
        """Whether this block starts right where `prev` ended (same channel, nothing lost or discarded between). Gaps
        inside this block don't count: see `gaps`"""
        return self.channel == prev.channel and self.index == prev.next_index

    @property
    def wall_time(self) -> Optional[float]:
        """Best wall-clock time (`time.time()` seconds) of the first sample: `hw_time` when the radio's clock holds a date
        (after 2000-01-01; a clock counting from 0 since power-up doesn't), else `time` taken to the wall clock, else
        None"""
        if self.hw_time is not None and self.hw_time >= _EPOCH_2000:
            return self.hw_time
        if self.time is not None:
            return time.time() - (time.monotonic() - self.time)
        return None

@dataclass
class StreamChanges:
    """What `Device.take_stream_changes` gives: events [(index, kind, value, channel)], the settings changed along the
    stream; stamps [(index, seconds, channel)], the radio's clock; discard, the index before which to skip. And two figures
    as they are now: settle, how many samples after a change may still be settling; overload {channel: (over, total)},
    the converter's samples at full scale counted so far where a DDC takes them ({}: none counted)"""
    events: list
    stamps: list
    discard: int
    settle: int = 0
    overload: dict = field(default_factory=dict)

def check_on_drop(on_drop):
    if on_drop not in (None, "raise"):
        raise ValueError(f"on_drop is None or 'raise', not {on_drop!r}")

def gap_check(on_drop, samples, meta):
    """err.Dropped (carrying the block) when on_drop is "raise" and samples were lost inside it"""
    if on_drop != "raise":
        return
    metas = meta if isinstance(meta, list) else [meta]
    lost = sum(n for m in metas for at, n in m.gaps if at > 0)   # (one before the first sample isn't inside it)
    if lost:
        e = err.Dropped(f"{lost:,} samples lost inside a block of {metas[0].count:,}"
                        + (f" (channels {[m.channel for m in metas if any(at for at, _ in m.gaps)]})" if len(metas) > 1 else ""))
        e.samples, e.meta, e.lost = samples, meta, lost
        raise e

class ShortRead(Exception):
    """A read given up on part way (see `Device._read_into`'s `until`): samples, meta (None with none)"""
    def __init__(self, samples, meta):
        super().__init__("read given up")
        self.samples, self.meta = samples, meta

class RxStream:
    """Fixed-size blocks from a device, receiving started on entry (if it wasn't) and stopped on exit

    Iterate it for blocks (or (block, RxMeta) with meta=True); `read()` gets one. channel: one, or several (blocks are
    then (channels, count), aligned; see Device.read). A `timeout` (seconds) bounds each
    block's wait; None waits as long as the device keeps delivering (a stalled device raises err.StreamStalled).
    stop, cut and the end of a file: see `Device.stream`.
    """
    def __init__(self, device, count, timeout=None, meta=False, channel=0, flush=True, on_drop=None, latest=False,
                 stop=None, cut=False, heard=None, context=False, *, block):
        self._block = block     # the device's: the next (samples, meta), or None where the loop ends
        self.device, self.count, self.timeout, self.meta, self.channel = device, int(count), timeout, meta, channel
        self.on_drop, self.latest, self.stop, self.cut = on_drop, latest, stop, cut
        self._flush = flush
        self._started = False
        self._kinds = None if heard is None else frozenset(heard)
        self._context = context
        self._said = set()   # the channels whose first block has said its context
        self._heard = collections.deque()   # events of those kinds, until a block says them (`heard`)

    @property
    def heard(self) -> tuple:
        """The events of the kinds asked for with `stream(heard=)` not given to a block yet: after the loop ends, or an error
        ends it (a stall's `RxEvent("stall")` comes before the `err.StreamStalled`), what the last block did not carry"""
        return tuple(self._heard)

    def _hear(self, event):
        self._heard.append(event)

    def __enter__(self):
        if not self.device.state["rx"]:
            chans = (self.channel,) if np.isscalar(self.channel) else tuple(self.channel)
            # (channel 0 alone: the last channels will do, if it is one of them)
            self.device.start_rx(channels=None if chans == (0,) and 0 in self.device.rx_channels else chans)
            self._started = True
        elif self._flush:
            self.device.flush()
        if self._kinds is not None:
            self.device.on_event(self._hear, kinds=self._kinds)
        return self

    def __exit__(self, *exc):
        if self._kinds is not None:
            try:
                self.device.off_event(self._hear)
            except ValueError:
                pass
        try:
            if self._started and self.device.state["rx"]:
                self.device.stop_rx()
        except Exception:
            if exc[0] is None:
                raise
            # (the loop ended with an exception: a radio or server that is gone answers `stop_rx` with another, which is not the
            # one to tell, so the program's `except err.Lost` still runs)
        finally:
            self._started = False

    def read(self):
        return self.device.read(self.count, timeout=self.timeout, meta=self.meta, channel=self.channel, on_drop=self.on_drop,
                                latest=self.latest)

    def __iter__(self):
        while self.device.state["rx"] and not (self.stop is not None and self.stop.is_set()):
            block = self._next()
            if block is None:
                return
            x, m = block
            for x, m in (_cut(x, m) if self.cut else ((x, m),)):
                yield (x, self._with_context(self._with_heard(m))) if self.meta else x

    def _with_heard(self, m):
        """`m` with the events heard since the last block (`RxMeta.heard`; the first channel's, of several)"""
        if not self._heard:
            return m
        heard = tuple(self._heard)
        self._heard.clear()
        if isinstance(m, list):
            return [dataclasses.replace(m[0], heard=heard), *m[1:]]
        return dataclasses.replace(m, heard=heard)

    def _with_context(self, m):
        """`m` with how it was received (`RxMeta.context`) where `stream(context=True)` asked, on a channel's first block and
        on one a setting changed in: the frequency and rate of the block's first sample (so a piece `cut` before a retune says
        where it was), the rest as of when this was called (a change made since then may be in it)"""
        if not self._context:
            return m
        metas = m if isinstance(m, list) else [m]
        out = []
        for one in metas:
            if one.channel not in self._said or any(e.kind in SETTING_KINDS for e in one.events):
                self._said.add(one.channel)
                context = self.device.get_rx_context(one.channel)
                # (the frequency and rate are the block's first sample's: a piece before a retune says where it was)
                context = dataclasses.replace(context, freq=one.freq if one.freq is not None else context.freq,
                                              rate=one.rate if one.rate is not None else context.rate)
                one = dataclasses.replace(one, context=context)
            out.append(one)
        return out if isinstance(m, list) else out[0]

    def _next(self):
        """The next (samples, meta) for the loop, or None where it ends"""
        block = self._block(self.count, self.timeout, self.channel, self.latest, self.stop)
        if block is not None:
            gap_check(self.on_drop, *block)
        return block

def _cut(x, m):
    """(samples, meta) pieces of a block, split where the frequency or rate changed (`m`: a list for several channels)"""
    metas = m if isinstance(m, list) else [m]
    count = x.shape[-1]
    at = sorted({e.offset for one in metas for e in one.events if e.kind in ("freq", "rate") and 0 < e.offset < count})
    for a, b in zip([0, *at], [*at, count]):
        if (a, b) == (0, count):
            yield x, m
        else:
            part = [_piece(one, a, b) for one in metas]
            yield x[..., a:b], part if isinstance(m, list) else part[0]

def _piece(m, a, b):
    """The RxMeta of samples a..b of the block `m` describes"""
    now = {"freq": m.freq, "rate": m.rate}
    now.update((e.kind, e.value) for e in m.events if e.offset <= a and e.kind in now)
    lead = sum(n for at, n in m.gaps if at == a)   # lost just before the piece
    gaps = (((0, lead),) if lead else ()) + tuple((at - a, n) for at, n in m.gaps if a < at < b)
    later = _elapsed(m, a)
    gain = {"start": m.gain_start_db, "end": m.gain_start_db}   # (a gain event is the total from its offset on)
    for e in sorted((e for e in m.events if e.kind == "gain" and e.channel == m.channel and isinstance(e.value, (int, float))), key=lambda e: e.offset):
        if e.offset <= a:
            gain["start"] = gain["end"] = e.value
        elif e.offset < b:
            gain["end"] = e.value
    return dataclasses.replace(
        m, gain_start_db=gain["start"], gain_end_db=gain["end"] if m.gain_start_db is not None else m.gain_end_db, index=m.index_at(a), count=b - a, freq=now["freq"], rate=now["rate"], gaps=gaps,
        discarded=m.discarded if a == 0 else 0,
        events=tuple(dataclasses.replace(e, offset=e.offset - a) for e in m.events if a <= e.offset < b),
        time=None if m.time is None else m.time + later, hw_time=None if m.hw_time is None else m.hw_time + later)

def _elapsed(m, a):
    """Seconds from the first sample of the block `m` describes to its sample `a`, each stretch at the rate it ran at
    (samples lost at a change are counted at the new rate)"""
    t, at, rate = 0.0, m.index, m.rate
    for e in sorted((e for e in m.events if e.kind == "rate" and e.offset <= a), key=lambda e: e.offset):
        change = m.index_at(e.offset) - sum(n for o, n in m.gaps if o == e.offset > 0)
        t += (change - at) / rate if rate else 0.0
        at, rate = change, e.value
    return t + ((m.index_at(a) - at) / rate if rate else 0.0)

def sample_time(rate, total, age, index):
    """time.monotonic() of sample `index`, from the last delivery: `total` samples were in by `age` seconds ago"""
    if age is None or not rate:
        return None
    return time.monotonic() - age - (total - index) / rate
