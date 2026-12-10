"""Transmitting: start, write, watch the counts, stop. Runs on the simulated radio, which sends nothing anywhere."""
import numpy as np

import pysdrlib

# --8<-- [start:basic]
sdr = pysdrlib.device("sim", transmit=True)   # (the simulator transmits only when asked to; a HackRF or B210 just can)
sdr.open()
sdr.set_tx_sample_rate(2e6)
sdr.set_tx_freq(915e6)
sdr.set_tx_gain(0.0)                          # start at the bottom of the range, and come up as you need to

tone = 0.5 * np.exp(2j * np.pi * 100e3 / 2e6 * np.arange(20_000)).astype(np.complex64)   # full scale is +-1

sdr.start_tx()
for _ in range(10):
    sdr.write(tone)                           # blocks while the queue is full: this is your pacing
print(sdr.get_tx_stats())                     # written, sent, underruns, pending
sdr.stop_tx(drain=True)                       # wait for all of it to go out (without: stop at once, dropping the rest)
# --8<-- [end:basic]

# --8<-- [start:timeout]
sdr.start_tx()
sent = sdr.write(tone, timeout=0.5)           # how many samples were queued in time
if sent < len(tone):
    sdr.write(tone[sent:])                    # carry on from there
sdr.stop_tx(drain=True)
# --8<-- [end:timeout]
sdr.close()
