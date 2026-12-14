from pathlib import Path


def get_include() -> str:
    """The directory of the C++ headers pysdrlib shares, for a program building its own extension: its FFT,
    `#include "pysdrlib/fft/fft.hpp"` (complex transforms in single or double precision, sizes with factors of 2, 3 and
    5 that 8 divides, fast with AVX2; `fft.hpp` says how to compile and call it), and what the CPU can run,
    `#include "pysdrlib/convert/cpu.hpp"` (`hw::cpu().avx2` and `.avx512`; `PYSDRLIB_SIMD` caps them)."""
    return str(Path(__file__).parent / "include")
