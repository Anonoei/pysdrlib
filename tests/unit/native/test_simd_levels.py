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


def test_air_mixing_builds_agree():
    """The air's mixing loops are built for any CPU, with AVX2 and with AVX-512: every build this CPU runs gives the same bits"""
    import numpy as np
    levels = samples.air_levels()
    assert levels[0] == "generic" and samples.air_simd() in levels
    rng = np.random.default_rng(3)
    buf = (rng.standard_normal(30011) + 1j * rng.standard_normal(30011)).astype(np.complex64)
    p = np.zeros(25)
    p[1], p[4], p[3], p[5], p[6], p[7], p[9], p[10], p[11] = 1e6, 1e6, 500, 3.3e-5, 1e-7, 3e8, 1234.5, 1e9, 1.0
    p[13:19] = [1e3, 2e3, 3e3, 10, -5, 2]
    lo, hi, delayed = samples.air_range(p, 20003)
    assert delayed
    mixed, rotated = {}, {}
    for level in levels:
        out = np.zeros(20003, np.complex64)
        samples.air_mix(out, buf, int(lo) - 8, p, False, level)
        mixed[level] = out.tobytes()
        out = np.ones(20003, np.complex64)
        samples.air_rotate(out, 0.1, 100.0, 3.0, 1e6, level)
        rotated[level] = out.tobytes()
    assert len(set(mixed.values())) == 1 and len(set(rotated.values())) == 1


def test_noise_tones_and_flaws_agree_across_builds_and_block_sizes():
    """The simulated radios' noise, tones, phase walk and receiver flaws: every build gives the same bits, and noise is a
    function of its counter alone (any cut into blocks gives the same samples)"""
    import numpy as np
    key = [11, 22, 33, 44]
    x = np.exp(2j * np.pi * 0.01 * np.arange(10007)).astype(np.complex64)
    seen = {}
    for level in samples.air_levels():
        a = np.zeros(10007, np.complex64)
        samples.noise_add(a, key, 5, 0.5, level)
        b = np.zeros(10007, np.complex64)
        samples.tone_add(b, 3.0, 0.0123, 0.5, level)
        c = x.copy()
        end = samples.phase_walk(c, 0.3, 1e-2, key, 0, level)
        d = np.empty(10007, np.complex64)
        samples.receiver_flaws(d, x, np.complex64(0.7 + 0.2j), 0.01, 0.5, 20.0, 0.1 + 0.05j, level)
        samples.clip_unit(d, level)
        seen[level] = (a.tobytes(), b.tobytes(), c.tobytes(), end, d.tobytes())
    assert len(set(seen.values())) == 1
    whole = np.zeros(4000, np.complex64)
    samples.noise_add(whole, key, 0, 1.0)
    parts = np.zeros(4000, np.complex64)
    for at in (0, 1000, 1001, 3000):
        end = {0: 1000, 1000: 1001, 1001: 3000, 3000: 4000}[at]
        samples.noise_add(parts[at:end], key, at, 1.0)
    assert whole.tobytes() == parts.tobytes()
    assert abs(whole.real.std() - 1) < 0.05 and abs(whole.imag.std() - 1) < 0.05 and abs(whole.mean()) < 0.1
