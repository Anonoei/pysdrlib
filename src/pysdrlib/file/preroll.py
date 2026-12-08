"""`PreRoll`: the last seconds of a stream, held in memory, to write to a file when something happens

    pre = PreRoll(seconds=2.0)
    while True:
        x, meta = sdr.read(65536, meta=True)
        pre.feed(x, meta)
        if fired(x):
            sink = pre.start("event.sigmf", context=sdr.get_rx_context(), mark="trigger")  # the 2 s before, then:
            ...                                                                            # sink.write(x, meta=meta)
            sink.close()

Each block is kept with its `RxMeta`, so the file written says what a recording made as it went would: its date is the
first sample's (`FileSink` takes it from the meta), with the retunes and lost samples in place. A block of another sample
rate starts the buffer over (a SigMF recording has one rate). Samples without an `RxMeta` can be fed with `rate=` and
`freq=` instead: the meta is made up for them, as received just now.
"""
import time
from collections import deque
from typing import Optional

import numpy as np

from ..base.stream import RxMeta
from . import settings
from .sink import FileSink

__all__ = ["PreRoll"]

class PreRoll:
    """The last `seconds` of the blocks fed to it (at least that, in whole blocks). max_samples: the most it holds: a
    rate at which `seconds` would be more (None: `settings.preroll.MAX_SAMPLES`, 64 Mi) holds nothing, and `refused` says why (until the rate is lower again)"""
    def __init__(self, seconds: float, max_samples: Optional[int] = None):
        if not seconds > 0:
            raise ValueError(f"a pre-roll holds over 0 seconds, not {seconds!r}")
        self.seconds = float(seconds)
        self.max_samples = int(settings.preroll.MAX_SAMPLES if max_samples is None else max_samples)
        self.blocks: deque = deque()   # (samples, RxMeta), oldest first
        self.held = 0                   # samples in `blocks`
        self.refused = ""               # why it holds nothing now, "" while it holds
        self._next = 0                  # the index a block fed without a meta gets

    @property
    def rate(self) -> Optional[float]:
        """The sample rate of what is held, None when it holds nothing"""
        return self.blocks[-1][1].rate if self.blocks else None

    @property
    def held_seconds(self) -> float:
        return self.held / self.rate if self.blocks and self.rate else 0.0

    def clear(self):
        self.blocks.clear()
        self.held = 0

    def feed(self, samples, meta: Optional[RxMeta] = None, *, rate: Optional[float] = None,
             freq: Optional[float] = None) -> bool:
        """Keep a block (copied: a reader may reuse its buffer), with the `RxMeta` it was read with, or its `rate` and
        `freq` (`freq` None: 0). Drops the oldest blocks past `seconds`. -> True when `refused` changed"""
        x = np.array(samples, copy=True)
        if x.ndim != 1:
            raise ValueError(f"a pre-roll holds 1-D samples (one channel), got shape {x.shape}")
        n = len(x)
        if meta is None:
            if rate is None:
                raise ValueError("feed() takes the block's RxMeta, or its rate=")
            meta = RxMeta(index=self._next, count=n, freq=0.0 if freq is None else freq, rate=float(rate),
                          time=time.monotonic() - n / float(rate))
        self._next = meta.next_index
        refused = ("" if self.seconds * meta.rate <= self.max_samples else
                   f"{self.seconds:g} s at {meta.rate:g} S/s is more than {self.max_samples:,} samples to hold")
        changed, self.refused = refused != self.refused, refused
        if refused or (self.blocks and meta.rate != self.rate):
            self.clear()
        if refused or not n:
            return changed
        self.blocks.append((x, meta))
        self.held += n
        while len(self.blocks) > 1 and self.held - len(self.blocks[0][0]) >= self.seconds * meta.rate:
            self.held -= len(self.blocks.popleft()[0])
        return changed

    def start(self, path, fmt=None, *, mark: Optional[str] = None, **sink) -> FileSink:
        """A `FileSink` opened at `path` (its keyword arguments in `sink`: `sigmf`, `context`, `description`...; `clip`
        defaults to True) with what is held written to it, and let go of. Write what follows to it (with each block's
        meta) and close it. mark: a SigMF annotation's label at the first sample after what was held (a trigger)"""
        if self.refused:
            raise ValueError(f"nothing is held: {self.refused}")
        sink.setdefault("clip", True)
        out = FileSink(path, fmt, **sink)
        out.open()
        try:
            for x, meta in self.blocks:
                out.write(x, meta=meta)
            if mark is not None:
                out.annotate(label=mark)
        except BaseException:
            out.close()
            raise
        self.clear()
        return out

    def write(self, path, fmt=None, **sink) -> FileSink:
        """Write what is held to `path` and close it (`start`'s arguments), keeping it held. -> the sink, closed (its
        `path`, `count`...)"""
        blocks = list(self.blocks)
        out = self.start(path, fmt, **sink)
        out.close()
        self.blocks.extend(blocks)
        self.held = sum(len(x) for x, _ in blocks)
        return out
