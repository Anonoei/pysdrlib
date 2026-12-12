"""A server told what sits between its radio and the air (examples/frontends.json: LNBs, an upconverter and HPA,
antennas): clients tune over-the-air frequencies. Needs pip install pysdrlib[remote]. Runs on the simulated radio."""
from pathlib import Path

import pysdrlib
from pysdrlib.base.antennas import format_antenna
from pysdrlib.base.caps import Chain
from pysdrlib.remote import Server

FILE = Path(__file__).with_name("frontends.json")

# --8<-- [start:server]
server = Server("tcp://127.0.0.1:0", devices=["sim"], frontends=FILE, allow_tx=True)   # `pysdrlib server --frontends FILE --allow-tx`
server.start()
# --8<-- [end:server]

# --8<-- [start:client]
sdr = pysdrlib.open(f"{server.endpoint}/sim", init_kwargs={"channels": 2, "transmit": True})
for c in sdr.get_chains():                                   # every chain, receive and transmit, with all it says
    print(c.direction, c.channel, c.name, c.polarization, f"LO {c.lo / 1e6:g} MHz", format_antenna(c.describe()))

sdr.set_rx_sample_rate(2e6)
sdr.set_rx_freq(10.4895e9)                                   # over the air: the radio tunes 739.5 MHz, behind the LNB
context = sdr.get_rx_context(channel=1)                      # what a recording keeps of channel 1's receive chain
print(context.chain.name, context.chain.polarization, context.chain.lo, context.chain.to_if(context.freq))

up = next(c for c in sdr.get_chains() if c.direction == "tx")
sdr.set_tx_freq(2.40025e9)                                   # over the air: the radio transmits at 432.25 MHz
                                                             # (the sim has one synthesizer: this retunes it for rx too)
print(up.name, "radio frequency:", up.to_if(sdr.get_tx_freq()))
# --8<-- [end:client]
assert context.chain.name == "LNB, horizontal" and up.to_if(sdr.get_tx_freq()) == 432.25e6
sdr.close()
server.stop()

# --8<-- [start:local]
local = pysdrlib.open("sim")                                 # a radio of your own, no server: say it in Python
local.set_chains([Chain(direction="rx", lo=9.75e9, antenna="ANT500", name="LNB")])
local.set_rx_freq(10.4895e9)
# --8<-- [end:local]
assert local.get_rx_context().chain.lo == 9.75e9
local.close()
