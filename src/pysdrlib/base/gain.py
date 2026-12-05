"""Gain arithmetic, pure: what a device's stages can make, how a total is shared between them (`Device.set_rx_gain`),
and whether samples clip (`clip_fraction`, `Device.find_gain`)"""
import contextlib
import contextvars
import functools
import itertools
import weakref

import numpy as np

# The stage setters `Device` made from CAPS (a driver's own method of the same name is left alone)
GENERATED_SETTERS: "weakref.WeakSet" = weakref.WeakSet()

# Whether rounding a gain to a stage's step passes without a warning. It reaches `Device._clamp_gain` through drivers'
# gain hooks, so it is not an argument; a context variable keeps it to the thread that is making the gain call
_QUIET = contextvars.ContextVar("pysdrlib_quiet_gain_rounding", default=False)

@contextlib.contextmanager
def quiet_rounding():
    """For the length of a gain call whose steps are not the caller's choice (a fraction, a search)"""
    token = _QUIET.set(True)
    try:
        yield
    finally:
        _QUIET.reset(token)

def rounding_is_quiet():
    return _QUIET.get()

def clip_fraction(samples, level: float = 0.98):
    """The share of `samples` (full scale +-1, as a device gives them) with I or Q at `level` of full scale or beyond:
    the rule `Device.find_gain` goes by. A float for 1-D samples; for (channels, n), an array with each channel's.
    0 for no samples.

    (What `record` and `FileSink` count as `clipped` is another thing: samples the file's format could not hold.)"""
    x = np.asarray(samples)
    over = (np.abs(x.real) >= level) | (np.abs(x.imag) >= level)
    share = over.mean(axis=-1) if x.shape[-1] else np.zeros(x.shape[:-1])
    return float(share) if x.ndim == 1 else share

def settings_of(stages):
    """The total gains (dB, ascending) a direction's stages ({name: GainStage}) can make"""
    options = [stage_values(spec) for spec in stages.values()]
    if not options:
        return [0.0]
    if np.prod([len(o) for o in options], dtype=float) > 1e5:   # too many to list: whole dB across the range
        lo, hi = sum(min(o) for o in options), sum(max(o) for o in options)
        return sorted(set(np.arange(lo, hi, 1.0).tolist()) | {hi})
    return sorted({round(sum(combo), 6) for combo in itertools.product(*options)})

# --- the gain split (Device._split_gain), cached: a device's stages are fixed, and a GUI's gain slider asks again and again
@functools.lru_cache(maxsize=1024)
def split(stages, reserve, by_db, total, name):
    """{stage: gain} sharing `total` between `stages` ((name, GainStage) pairs, in signal order); see `_split_gain`"""
    names = [n for n, _ in stages]
    spec = dict(stages)
    options = [stage_values(spec[n]) for n in names]
    if np.prod([len(o) for o in options], dtype=float) > 1e6:
        raise NotImplementedError(f"{name}: too many gain combinations to search; split it in the driver")

    def load(n, v):
        span = spec[n].max - spec[n].min
        return v - spec[n].min if by_db else ((v - spec[n].min) / span if span else 0.0)

    def best_of(combos):
        best, best_key = None, None
        for combo in combos:
            total_db = sum(combo)
            used = [load(n, v) for n, v in zip(names, combo) if n not in reserve]
            key = (round(abs(total_db - total), 9), total_db > total,
                   sum(v - spec[n].min for n, v in zip(names, combo) if n in reserve),
                   (max(used) - min(used)) if used else 0.0,
                   tuple(-v for v in combo))   # a tie: gain nearer the antenna (stages are listed in signal order)
            if best_key is None or key < best_key:
                best, best_key = combo, key
        return best, best_key

    if reserve:   # first without the reserve stages
        held = [o if n not in reserve else (spec[n].min,) for n, o in zip(names, options)]
        combo, key = best_of(itertools.product(*held))
        steps = [resolution(spec[n]) for n in names if n not in reserve]
        if combo is not None and key[0] <= (min(steps) if steps else 0):
            return tuple(zip(names, combo))
    combo, _ = best_of(itertools.product(*options))
    return tuple(zip(names, combo))

def resolution(spec):
    """The finest change a stage can make"""
    values = sorted(set(stage_values(spec)))
    gaps = [b - a for a, b in zip(values, values[1:])]
    return min(gaps) if gaps else 0

def stage_values(spec):
    """The gains a stage can be set to: its table, its steps, or (continuous) whole dB from its least, and its most"""
    if spec.values:
        return tuple(spec.values)
    step = spec.step or 1
    if all(isinstance(v, int) for v in (spec.min, spec.max, step)):
        return tuple(range(spec.min, spec.max + 1, step))
    values = [v for v in np.arange(spec.min, spec.max + step / 2, step).tolist() if v <= spec.max + 1e-9]
    if values and abs(values[-1] - spec.max) <= 1e-9:
        values[-1] = spec.max
    elif not spec.step:
        values.append(spec.max)
    return tuple(values)
