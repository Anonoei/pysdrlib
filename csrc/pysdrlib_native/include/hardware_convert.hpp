#pragma once

// Raw samples <-> complex64, for every layout a SampleFormat can describe. This is the one implementation
// of the conversion: the devices' receive path (hardware_rx.hpp) and pysdrlib.base.convert both use it.
//
//     decode_samples(fmt, raw, count, out)    raw -> complex64 in [-1, 1]
//     encode_samples(fmt, in, count, raw)     complex64 in [-1, 1] -> raw, rounded to nearest and clamped
//     outside_samples(fmt, in, count)          how many components that clamps (integer formats of 8 or 16 bits)
//
// The loops are convert/loops.inl's, built for any CPU and with AVX2 (csrc/pysdrlib_native/convert, linked into every
// extension); the first conversion picks the build this CPU runs (pysdrlib/convert/cpu.hpp: PYSDRLIB_SIMD caps it), on every
// platform and compiler. Their arithmetic matches pysdrlib's numpy reference (tests/reference) to the last bit.

#include <complex>
#include <stdexcept>

#include "hardware_format.hpp"
#include "pysdrlib/convert/cpu.hpp"
#include "convert/table.hpp"

namespace hw {

using cfloat = std::complex<float>;

// Throws std::invalid_argument for a layout the conversion cannot handle
inline void check_format(const SampleFormat& f) {
    bool ok;
    if (f.packed) ok = f.kind == SampleKind::Int && (f.bits == 12 || f.bits == 4) && f.storage_bits == f.bits;
    else if (f.kind == SampleKind::Float)
        ok = f.bits == f.storage_bits && (f.storage_bits == 16 || f.storage_bits == 32 || f.storage_bits == 64);
    else ok = (f.storage_bits == 8 || f.storage_bits == 16 || f.storage_bits == 32 || f.storage_bits == 64)
              && f.bits >= 1 && f.bits <= f.storage_bits;
    if (!ok) throw std::invalid_argument("unsupported sample format");
}

// The build of the loops this CPU runs, chosen at the first call (so PYSDRLIB_SIMD for them is the process's)
inline const Convert& converter() {
    if (simd_call_cap() < Simd::avx2) return convert_generic;   // a call's own `simd=` (SimdCap)
    static const Convert& c = []() -> const Convert& {
#ifdef HW_X86
        if (simd_level() >= Simd::avx2 && convert_avx2.avx2) return convert_avx2;
#endif
        return convert_generic;
    }();
    return c;
}

// `count` complex samples at `src` (in layout `f`) -> complex64 in [-1, 1] at `out`.
inline void decode_samples(const SampleFormat& f, const unsigned char* src, size_t count, cfloat* out) {
    converter().decode(f, src, count, reinterpret_cast<float*>(out));
}

// Components of `count` complex64 samples that encoding as `f` saturates (see outside_small): integer formats of 8 or 16
// bits, not packed. Throws std::invalid_argument for another
inline size_t outside_samples(const SampleFormat& f, const cfloat* in, size_t count) {
    if (f.kind == SampleKind::Float || f.packed || (f.storage_bits != 8 && f.storage_bits != 16))
        throw std::invalid_argument("outside: integer formats of 8 or 16 bits, not packed");
    return converter().outside(f, reinterpret_cast<const float*>(in), count);
}

// `count` complex samples at `in` -> layout `f` at `dst` (f.bytes_per_sample() * count bytes), rounded to
// the nearest value and clamped to the format's range
inline void encode_samples(const SampleFormat& f, const cfloat* in, size_t count, unsigned char* dst) {
    converter().encode(f, reinterpret_cast<const float*>(in), count, dst);
}

}  // namespace hw
