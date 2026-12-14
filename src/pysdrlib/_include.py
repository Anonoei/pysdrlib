from pathlib import Path


def get_include() -> str:
    """The directory of the C++ headers pysdrlib shares, for a program building its own extension: its FFT,
    `#include "pysdrlib/fft/fft.hpp"` (complex transforms in single or double precision, sizes with factors of 2, 3 and
    5 that 8 divides, fast with AVX2; `fft.hpp` says how to compile and call it), and what the CPU can run,
    `#include "pysdrlib/convert/cpu.hpp"` (`hw::cpu().avx2` and `.avx512`; `hw::simd_level("MY_SIMD")` is the widest level, capped by the
    variable you name, `PYSDRLIB_SIMD` by default; `HW_TARGET("avx2")` marks a function built for it)."""
    return str(Path(__file__).parent / "include")
