"""Events: what a stream reports, heard by a callback instead of looked for in each block (simulated radio)."""
import pysdrlib
from pysdrlib.base.stream import SETTING_KINDS

sdr = pysdrlib.device("sim", realtime=False)
sdr.open()
sdr.initialize(freq=100e6, rate=1e6)

# --8<-- [start:events]
heard = []

@sdr.on_event                     # every kind; on_event(callback, kinds={"loss", "stall"}) picks some
def note(event):
    heard.append(event)           # (runs in the thread that is reading: nothing to lock)

sdr.start_rx()
sdr.drop(1000)                    # the simulated radio loses samples on request
sdr.set_locked(ref=False)         # ... and its reference lock, and overloads (`overload`)
for _ in range(40):
    x, meta = sdr.read(65536, meta=True)
print([(e.kind, e.index, e.missing) for e in heard if e.kind == "loss"], meta.ref_locked)
print(sdr.poll_events())          # between reads: locks, and a stall nobody read into
print(sdr.status()["rx_freq"], "kinds also in RxMeta.events:", sorted(SETTING_KINDS))
# --8<-- [end:events]
sdr.close()
assert any(e.kind == "loss" and e.missing == 1000 for e in heard)
