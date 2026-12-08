"""The conversion's loops are built twice, for any CPU and with AVX2 (csrc/pysdrlib_native/include/convert/loops.inl),
and the CPU picks one. Both must give the same bits: every layout decoded, encoded and counted for clipping, in a process
on the generic build (PYSDRLIB_SIMD=generic) and in this one, hashed"""
import json
import os
import subprocess
import sys

import pytest

from pysdrlib.base.lib import samples

HASHES = r"""
import hashlib, json
import numpy as np
from pysdrlib.base import convert
from pysdrlib.base.lib import samples

S = convert.SampleFormat
FORMATS = [S("int", 8, 8), S("uint", 8, 8), S("int", 16, 16), S("uint", 16, 16), S("int", 12, 16), S("int", 32, 32),
           S("uint", 32, 32), S("int", 64, 64), S("float", 16, 16), S("float", 32, 32), S("float", 64, 64),
           S("int", 12, 12, packed=True), S("int", 4, 4, packed=True),
           S("int", 16, 16, byteorder=">"), S("float", 32, 32, byteorder=">"), S("float", 16, 16, byteorder=">")]
rng = np.random.default_rng(7)
n = 100_003   # (not a multiple of any vector: the tails too)
x = (rng.uniform(-1.3, 1.3, n) + 1j * rng.uniform(-1.3, 1.3, n)).astype(np.complex64)
x[::97] = np.nan
x[1::101] = np.inf
x[2::103] = -np.inf
raw = rng.integers(0, 256, 3 * n + 7, dtype=np.uint8)
def h(a):
    return hashlib.sha256(np.ascontiguousarray(a).view(np.uint8).tobytes()).hexdigest()
out = {"simd": samples.simd()}
for f in FORMATS:
    out[f"decode {f} {f.byteorder}"] = h(f.to_complex64(raw[: n * f.bytes_per_sample]))
    out[f"encode {f} {f.byteorder}"] = h(f.from_complex64(x))
    if f.kind != "float" and not f.packed and f.storage <= 16:
        out[f"outside {f}"] = f.outside(x)
print(json.dumps(out))
"""


def hashes(level=None):
    env = dict(os.environ)
    env.pop("PYSDRLIB_SIMD", None)
    if level:
        env["PYSDRLIB_SIMD"] = level
    done = subprocess.run([sys.executable, "-c", HASHES], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.skipif(not samples.cpu()["avx2"], reason="this CPU has no AVX2: only the generic build runs")
def test_both_builds_give_the_same_bits():
    wide, generic = hashes(), hashes("generic")
    assert (wide.pop("simd"), generic.pop("simd")) == ("avx2", "generic")
    assert wide == generic


def test_the_level_can_only_be_capped():
    assert hashes("generic")["simd"] == "generic"
    assert hashes("avx2")["simd"] == ("avx2" if samples.cpu()["avx2"] else "generic")
    assert hashes("nonsense")["simd"] == samples.simd()
