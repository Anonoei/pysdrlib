"""`set_rx_gain_mode("track")` and `("track-clip")`: `Device.find_gain` kept up to date as the signal changes.

A tracked channel's gain is searched again (`find_gain(goal=...)`, from the gain it has: `near=`) when:

- receiving starts, or the channel is retuned (its frequency or rate changed): at once;
- a read clips (more than `settings.track.MAX_CLIP` of the samples of any `settings.track.LOOK` of it, or 8 within
  64 samples): at once, at most every `settings.track.CLIP_HOLD` seconds;
- the converter overloads where its samples don't show it (`RxMeta.overload`, through a DDC: a strong signal outside
  the band): the same. One seen clean since the last search counts at once; one that never was (still overloaded at the
  least gain), every `settings.track.MIN_INTERVAL` seconds;
- the noise floor (`gain.quiet_floor` of the end of a read, looked at every `settings.track.FLOOR_EVERY` seconds) has moved `settings.track.DRIFT_DB` from where it was
  after the last search, and stayed there `settings.track.HOLD` seconds (a band that got busier or quieter), at most
  every `settings.track.MIN_INTERVAL` seconds.

A search after clipping may not see what clipped (a burst that comes once in a while), so the gain it ends on is held
`settings.track.BACKOFF_DB` below the one that did, and so are later searches', until the channel is retuned, the floor
moves, or the mode is set again.

The search runs between reads, never inside one: after the `read` that saw the change, before the next. Its own reads
take samples from the stream, so the next read starts later (its `RxMeta.index` jumps), and a gain it changed is a
"gain" event of that read's `RxMeta.events`, as any `find_gain` while receiving leaves. The hold keeps the gain from hunting on a signal that comes and goes. A remote device
tracks on the client: the server is set to "manual" and searches when asked (`find_gain` there).

The radio's own AGC is off while tracking. `set_rx_gain` doesn't stop it (the next search may move the gain again):
`set_rx_gain_mode("manual")` does."""
import math

import numpy as np

from .. import err
from . import gain as _gain
from . import settings

MODES = {"track": "snr", "track-clip": "clip"}   # gain mode -> find_gain's goal

def add_modes(caps):
    """The tracking modes in `caps.gain_modes["rx"]`, for a receiver with gain stages"""
    if caps.gains.get("rx"):
        modes = caps.gain_modes.setdefault("rx", ["manual"])
        caps.gain_modes["rx"] = list(modes) + [m for m in MODES if m not in modes]
    return caps

def check_search(mode, seconds, headroom_db):
    """(seconds or None, headroom_db or None) as `set_rx_gain_mode` takes them: only a tracking mode searches"""
    if (seconds is not None or headroom_db is not None) and mode not in MODES:
        raise err.InvalidValue(f"set_rx_gain_mode: seconds and headroom_db are a tracking mode's ({', '.join(MODES)}), "
                               f"not {mode!r}'s")
    if seconds is not None and not (math.isfinite(seconds) and seconds > 0):
        raise err.InvalidValue(f"set_rx_gain_mode: seconds is more than 0, not {seconds!r}")
    if headroom_db is not None and not (math.isfinite(headroom_db) and headroom_db >= 0):
        raise err.InvalidValue(f"set_rx_gain_mode: headroom_db is 0 or more, not {headroom_db!r}")
    return None if seconds is None else float(seconds), None if headroom_db is None else float(headroom_db)

def samples(seconds, rate):
    """`find_gain`'s count for looks of `seconds` at `rate`: no fewer than a floor can be taken from, no more than
    `settings.track.MOST`"""
    return int(min(max(seconds * rate, settings.track.LEAST), settings.track.MOST))

def _clips(samples):
    """Whether any `settings.track.LOOK` of a read clips (a long one's share of the whole would hide a burst)"""
    parts = np.asarray(samples).view(np.float32)
    # (nearly every read is nowhere near full scale: the least and most say so far quicker than counting)
    if not parts.size or (parts.max() < _gain.CLIP_LEVEL and parts.min() > -_gain.CLIP_LEVEL):
        return False
    return any(_gain.clip_share(samples[max(0, end - settings.track.LOOK):end]) > settings.track.MAX_CLIP
               for end in range(len(samples), 0, -settings.track.LOOK))

class Tracker:
    """One channel's: what its last search found, and what has changed since"""
    def __init__(self, goal, seconds=None, headroom_db=None):
        self.goal, self.seconds, self.headroom_db = goal, seconds, headroom_db
        self.started = False    # it has searched since tracking began
        self.floor = None       # the floor seen after it (dB per bin)
        self.since = None       # when the floor first stood away from that (monotonic seconds)
        self.last = -math.inf   # when it searched
        self.looked = -math.inf   # when the floor was last computed
        self.clean = False      # the converter was seen not overloaded since it searched
        self.ceiling = None     # the most gain [dB] after one that clipped (None: any)
        self.tuned = None       # the (freq, rate) of the last block read

    def clipped(self, gain_db):
        """A read at `gain_db` clipped (or overloaded the converter): the gain stays below it"""
        most = gain_db - settings.track.BACKOFF_DB
        self.ceiling = most if self.ceiling is None else min(self.ceiling, most)

    def observe(self, now, samples, retuned, overload=None):
        """Why to search again after a read of `samples` (1-D, this channel's) whose `RxMeta.events` had a retune (a
        new frequency or rate) or not, and whose `RxMeta.overload` was `overload`, or None"""
        if not self.started:
            return "started"
        if retuned:
            self.ceiling = None
            return "retuned"
        tail = samples[-settings.track.LOOK:]
        held = now - self.last < settings.track.CLIP_HOLD
        if not held and _clips(samples):
            return "clipping"
        # (a server's counts come a few times a second: those of the search's own probes can arrive after it)
        if overload is not None and not held:
            if overload <= settings.track.MAX_CLIP:
                self.clean = True
            elif self.clean or now - self.last >= settings.track.MIN_INTERVAL:
                return "the converter overloaded"
        if len(tail) < settings.track.LEAST:   # (too few for a floor: a read of a few hundred samples)
            return None
        if now - self.looked < settings.track.FLOOR_EVERY:
            return None
        self.looked = now
        floor = _gain.quiet_floor(tail)
        if self.floor is None:
            self.floor = floor
            return None
        if abs(floor - self.floor) <= settings.track.DRIFT_DB:
            self.since = None
            return None
        if self.since is None:
            self.since = now
        if now - self.since >= settings.track.HOLD and now - self.last >= settings.track.MIN_INTERVAL:
            self.ceiling = None
            return f"the floor moved {floor - self.floor:+.0f} dB"
        return None

    def searched(self, now):
        self.started, self.floor, self.since, self.last = True, None, None, now
        self.looked, self.clean = -math.inf, False
