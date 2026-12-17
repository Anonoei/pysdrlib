"""Two radios started at one instant of a shared clock, read aligned (simulated radios in an air: no hardware)."""
import shutil
import tempfile

import pysdrlib
from pysdrlib.air import Air

directory = tempfile.mkdtemp()
air = Air("example-group", directory=directory)

# --8<-- [start:group]
from pysdrlib import RxGroup  # noqa: E402

a = pysdrlib.open("sim", air=air)
b = pysdrlib.open("sim", air=air)
for radio in (a, b):
    radio.initialize(freq=915e6, rate=1e6)

with RxGroup([a, b]) as group:             # real hardware needs allow_hardware=True
    t = group.start(lead=0.5)              # both started at T of their shared clock
    blocks = group.read(100_000)
    print(f"started at {t:.3f}; aligned: {blocks.ok}; offset between them {blocks.offsets[1] * 1e6:.1f} us")
    for samples, meta in blocks:
        print(len(samples), meta.hw_time, meta.gaps)
# --8<-- [end:group]
a.close()
b.close()
assert blocks.ok and all(m.hw_time == t for m in blocks.meta)
shutil.rmtree(directory, ignore_errors=True)
