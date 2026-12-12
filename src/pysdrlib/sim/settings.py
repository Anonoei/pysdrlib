"""Tuning values of `pysdrlib.sim`, a class a module (docs/contributing.md, Settings)"""

class txqueue:
    PIECE = 0.01   # seconds of samples the transmit queue sends at a time
    LEAD = 0.02    # seconds before its time a piece is sent: a receiver in an air hears a stream without holes
