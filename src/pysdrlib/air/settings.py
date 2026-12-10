"""Tuning values of `pysdrlib.air`, a class a module (docs/contributing.md, Settings)"""

class air:
    LIST_SECONDS = 0.05   # how long a listing is reused, when a fresh one isn't asked for

class link:
    LIGHT = 299_792_458.0   # m/s: what a distance in the air is delayed by
    INTERP_TAPS = 8         # samples a delayed sample is interpolated from (a windowed sinc)

class channel:
    LEAD = 0.05           # seconds a wall-clock transmit channel publishes ahead of now (a radio's queue); `write` waits for the rest
