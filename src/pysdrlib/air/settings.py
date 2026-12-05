"""Tuning values of `pysdrlib.air`, a class a module (docs/contributing.md, Settings)"""

class air:
    LIST_SECONDS = 0.05   # how long a listing is reused, when a fresh one isn't asked for

class channel:
    LEAD = 0.05           # seconds a wall-clock transmit channel publishes ahead of now (a radio's queue); `write` waits for the rest
