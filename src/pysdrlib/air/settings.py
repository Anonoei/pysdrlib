"""Tuning values of `pysdrlib.air`, a class a module (docs/contributing.md, Settings)"""

class air:
    LIST_SECONDS = 0.05   # how long a listing is reused, when a fresh one isn't asked for

class link:
    LIGHT = 299_792_458.0   # m/s: what a distance in the air is delayed by
    INTERP_TAPS = 8         # samples a delayed sample is interpolated from (a windowed sinc)

class channel:
    LATE = 0.01           # seconds past its time that a timed first write may come: later is err.Late (a radio's late burst)
    LEAD = 0.05           # seconds a wall-clock transmit channel publishes ahead of now (a radio's queue); `write` waits for the rest

class process:
    CUSHION = 0.0005      # seconds after a block's last sample that the air process mixes it (what a transmitter has just written is there)
    BLOCK = 0.001         # seconds of a receiver's signal the air process makes at a time
    WAIT = 0.25           # seconds a receiver waits for a block that is late before it goes on without
    SLICE = 0.01          # seconds the air process works on one receiver that is behind before it turns to the others
    IDLE = 0.05           # seconds the air process sleeps at the most when nothing is due
    MAX_MESSAGE = 1 << 20   # bytes a request or reply may be
