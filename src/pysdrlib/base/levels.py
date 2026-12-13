"""Levels on one gain: what was received while a gain changed (tracking, a search, another program's change), put on the gain
it had when a program began, so that a signal that stays does not move as the gain follows it (`Device.read(at_gain=)`)"""
import numpy as np


def gain_changes(meta) -> list:
    """[(offset in the block, total gain [dB] from there on)] of the "gain" events of `meta`, in order"""
    return sorted((int(e.offset), float(e.value)) for e in meta.events
                  if e.kind == "gain" and e.channel == meta.channel and isinstance(e.value, (int, float)))


def to_gain(samples, meta, start_db, ref_db):
    """`samples` (one channel's block, `meta` its `RxMeta`) as they would have been at `ref_db` of gain: each stretch scaled by
    what its gain was against it. start_db: the gain the block began at; the changes in `meta.events` follow from there.
    Returns (the samples: `samples` itself where nothing needed scaling, the gain at the block's end)"""
    changes = gain_changes(meta)
    end = changes[-1][1] if changes else start_db
    if not changes and start_db == ref_db:
        return samples, end
    out = np.array(samples, copy=True)
    at, gain = 0, start_db
    for offset, new in [*changes, (len(out), end)]:
        offset = max(0, min(len(out), offset))
        if offset > at:
            if gain != ref_db:
                out[at:offset] *= np.float32(10 ** ((ref_db - gain) / 20))
            at = offset
        gain = new
    return out, end
