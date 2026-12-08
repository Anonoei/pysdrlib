// The sample conversion's loops, built twice: for any CPU of the platform (convert_base.cpp) and with AVX2
// (convert_avx2.cpp, which alone gets the AVX2 flag on x86-64). HW_LOOPS names the build and HW_LOOPS_TABLE its table
// (table.hpp), filled at the end; hardware_convert.hpp picks one when first used. One source for GCC, Clang and MSVC,
// as RPPS's kernels (MSVC can't build one function for another instruction set).
//
// Only plain loops over raw pointers, C library calls and this file's own functions (in a namespace of each build's):
// an inline function or template of a C++ library header compiled here with AVX2 could be the copy the linker keeps
// for everyone, and run on a CPU without it. The compiler fuses no multiply with an add (-ffp-contract=off; MSVC
// doesn't by default), so both builds give the same bits, which tools/bench_kernels.py checks.
//
// Never -ffast-math, -Ofast or /fp:fast: the rounding by (x + 12582912.0f) - 12582912.0f (1.5 * 2^23, which leaves x
// rounded to an integer, ties to even) is folded away to x by any compiler allowed to reassociate. -fno-trapping-math
// lets the encoder's clamps be vectorised (nothing here depends on floating-point exceptions).
#include "convert/table.hpp"

#include <math.h>
#include <stdint.h>
#include <string.h>
#if defined(__AVX2__)
#include <immintrin.h>
#endif

namespace hw {
namespace HW_LOOPS {
namespace {

#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_BIG_ENDIAN__
constexpr bool host_big_endian = true;
#else
constexpr bool host_big_endian = false;
#endif

template <typename T> struct Signed { static constexpr bool value = T(-1) < T(0); };

// Component i of the array at p, in the byte order `Big` (alignment-safe; compiles to plain vector loads)
template <typename T, bool Big>
inline T load(const unsigned char* p, size_t i) {
    unsigned char b[sizeof(T)];
    memcpy(b, p + i * sizeof(T), sizeof(T));
    if (Big != host_big_endian)
        for (size_t k = 0; k < sizeof(T) / 2; ++k) {
            const unsigned char t = b[k];
            b[k] = b[sizeof(T) - 1 - k];
            b[sizeof(T) - 1 - k] = t;
        }
    T v;
    memcpy(&v, b, sizeof(T));
    return v;
}

template <typename T, bool Big>
inline void store(unsigned char* p, size_t i, T v) {
    unsigned char b[sizeof(T)];
    memcpy(b, &v, sizeof(T));
    if (Big != host_big_endian)
        for (size_t k = 0; k < sizeof(T) / 2; ++k) {
            const unsigned char t = b[k];
            b[k] = b[sizeof(T) - 1 - k];
            b[sizeof(T) - 1 - k] = t;
        }
    memcpy(p + i * sizeof(T), b, sizeof(T));
}

// ---- IEEE half <-> float, in integer arithmetic (no _Float16 or F16C needed), rounding to nearest even as numpy ---- //
inline float half_to_float(uint16_t h) {
    const uint32_t sign = static_cast<uint32_t>(h & 0x8000u) << 16;
    const uint32_t exp = (h >> 10) & 0x1Fu, man = h & 0x3FFu;
    uint32_t bits;
    if (exp == 0) {
        if (man == 0) {
            bits = sign;
        } else {   // subnormal: man * 2^-24, exact in float
            const float v = static_cast<float>(man) * 5.9604644775390625e-8f;
            memcpy(&bits, &v, sizeof bits);
            bits |= sign;
        }
    } else if (exp == 31) {
        bits = sign | 0x7F800000u | (man << 13);   // inf, NaN (payload kept)
    } else {
        bits = sign | ((exp + 112) << 23) | (man << 13);
    }
    float out;
    memcpy(&out, &bits, sizeof out);
    return out;
}

inline uint16_t float_to_half(float x) {
    uint32_t f;
    memcpy(&f, &x, sizeof f);
    const uint16_t sign = static_cast<uint16_t>((f >> 16) & 0x8000u);
    const uint32_t a = f & 0x7FFFFFFFu;
    if (a >= 0x7F800000u) {   // inf, or NaN: kept a NaN (quiet), with what of its payload fits
        return a == 0x7F800000u ? sign | 0x7C00u : sign | 0x7E00u | static_cast<uint16_t>((a >> 13) & 0x3FFu);
    }
    if (a >= 0x477FF000u) return sign | 0x7C00u;   // >= 65520 rounds to inf
    if (a < 0x38800000u) {   // below 2^-14: a subnormal half (or zero): a * 2^24, rounded to even
        float v;
        memcpy(&v, &a, sizeof v);
        const float r = (v * 16777216.0f + 12582912.0f) - 12582912.0f;   // < 2^10: exact, ties to even
        return sign | static_cast<uint16_t>(r);
    }
    const uint32_t rounded = a + 0xFFFu + ((a >> 13) & 1u);   // round the 13 bits dropped to nearest even
    return sign | static_cast<uint16_t>((rounded - 0x38000000u) >> 13);   // rebias the exponent 127 -> 15
}

template <bool Big>
void half_in(const unsigned char* src, size_t count, float* out) {
    for (size_t i = 0; i < count; ++i) out[i] = half_to_float(load<uint16_t, Big>(src, i));
}

template <bool Big>
void half_out(const float* in, size_t count, unsigned char* dst) {
    for (size_t i = 0; i < count; ++i) store<uint16_t, Big>(dst, i, float_to_half(in[i]));
}

// ---- raw -> float ---- //
template <typename T, bool Big>
void scale_in(const unsigned char* src, size_t count, float offset, float scale, float* out) {
    for (size_t i = 0; i < count; ++i) out[i] = (static_cast<float>(load<T, Big>(src, i)) - offset) * scale;
}

template <typename T, bool Big>
void copy_in(const unsigned char* src, size_t count, float* out) {
    for (size_t i = 0; i < count; ++i) out[i] = static_cast<float>(load<T, Big>(src, i));
}

// ---- float -> raw ---- //
// The range of a `bits`-bit value held in a T
template <typename T>
inline void limits(int bits, T& lo, T& hi) {
    const bool whole = bits >= static_cast<int>(8 * sizeof(T));
    if (Signed<T>::value) {
        const uint64_t top = whole ? (uint64_t(1) << (8 * sizeof(T) - 1)) - 1 : (uint64_t(1) << (bits - 1)) - 1;
        hi = static_cast<T>(top);
        lo = static_cast<T>(-hi - 1);
    } else {
        hi = whole ? static_cast<T>(~T(0)) : static_cast<T>((uint64_t(1) << bits) - 1);
        lo = 0;
    }
}

// x -> the nearest integer of the format (ties to even), saturating at its range
template <typename T, bool Big>
void round_out(const float* in, size_t count, float scale, bool offset_binary, int bits, unsigned char* dst) {
    T lo, hi;
    limits<T>(bits, lo, hi);
    const double lo_d = static_cast<double>(lo), top = static_cast<double>(hi);   // top may round up past 2^53
    for (size_t i = 0; i < count; ++i) {
        float y = in[i] * scale;
        if (offset_binary) y = y + scale;
        const double r = nearbyint(static_cast<double>(y));
        T v;
        if (r >= top) v = hi;
        else if (!(r > lo_d)) v = lo;   // also catches NaN
        else v = static_cast<T>(r);
        store<T, Big>(dst, i, v);
    }
}

// The same result for formats of 16 bits or fewer, without a libm call per sample so the compiler can
// vectorise it. Clamping first is equivalent (the range ends are integers), and adding then subtracting
// 1.5 * 2^23 rounds a float of magnitude below 2^22 to the nearest integer, ties to even, in plain SSE2.
template <typename T, bool Big>
void round_out_small(const float* in, size_t count, float scale, bool offset_binary, int bits, unsigned char* dst) {
    T lo_t, hi_t;
    limits<T>(bits, lo_t, hi_t);
    const float lo = static_cast<float>(lo_t), hi = static_cast<float>(hi_t), magic = 12582912.0f;
    for (size_t i = 0; i < count; ++i) {
        float y = in[i] * scale;
        if (offset_binary) y = y + scale;
        y = y > lo ? y : lo;   // NaN -> lo
        y = y < hi ? y : hi;
        y = (y + magic) - magic;
        store<T, Big>(dst, i, static_cast<T>(static_cast<int32_t>(y)));   // via 32 bits: one SSE2 convert, then narrow
    }
}

// How many of `n` components `round_out_small` saturates: outside the range before rounding, NaN included (the same
// float operations, so a count of 0 means every value was encoded as it is)
template <typename T>
size_t outside_small(const float* in, size_t n, float scale, bool offset_binary, int bits) {
    T lo_t, hi_t;
    limits<T>(bits, lo_t, hi_t);
    const float lo = static_cast<float>(lo_t), hi = static_cast<float>(hi_t);
    size_t bad = 0;
    for (size_t i = 0; i < n; ++i) {
        float y = in[i] * scale;
        if (offset_binary) y = y + scale;
        bad += !(y >= lo && y <= hi);
    }
    return bad;
}

template <typename T, bool Big>
void cast_out(const float* in, size_t count, unsigned char* dst) {
    for (size_t i = 0; i < count; ++i) store<T, Big>(dst, i, static_cast<T>(in[i]));
}

inline double full_scale(const SampleFormat& f) {   // component magnitude that maps to 1.0
    if (f.kind == SampleKind::UInt) return (ldexp(1.0, f.bits) - 1.0) / 2.0;
    if (f.kind == SampleKind::Int) return ldexp(1.0, f.bits - 1);
    return 1.0;
}

template <bool Big>
void decode_plain(const SampleFormat& f, const unsigned char* src, size_t count, float* o) {
    const size_t n = 2 * count;   // components
    if (f.kind == SampleKind::Float) {   // already in range: no scaling
        if (f.storage_bits == 16) half_in<Big>(src, n, o);
        else if (f.storage_bits == 32) copy_in<float, Big>(src, n, o);
        else copy_in<double, Big>(src, n, o);
        return;
    }
    const bool is_unsigned = f.kind == SampleKind::UInt;
    const double fs = full_scale(f);
    const float scale = static_cast<float>(1.0 / fs);
    const float offset = is_unsigned ? static_cast<float>(fs) : 0.0f;   // offset binary: mid-scale is zero
    switch (f.storage_bits) {
        case 8:
            if (is_unsigned) scale_in<uint8_t, Big>(src, n, offset, scale, o);
            else scale_in<int8_t, Big>(src, n, offset, scale, o);
            break;
        case 16:
            if (is_unsigned) scale_in<uint16_t, Big>(src, n, offset, scale, o);
            else scale_in<int16_t, Big>(src, n, offset, scale, o);
            break;
        case 32:
            if (is_unsigned) scale_in<uint32_t, Big>(src, n, offset, scale, o);
            else scale_in<int32_t, Big>(src, n, offset, scale, o);
            break;
        default:
            if (is_unsigned) scale_in<uint64_t, Big>(src, n, offset, scale, o);
            else scale_in<int64_t, Big>(src, n, offset, scale, o);
    }
}

template <bool Big>
void encode_plain(const SampleFormat& f, const float* in, size_t count, unsigned char* dst) {
    const size_t n = 2 * count;
    if (f.kind == SampleKind::Float) {
        if (f.storage_bits == 16) half_out<Big>(in, n, dst);
        else if (f.storage_bits == 32) cast_out<float, Big>(in, n, dst);
        else cast_out<double, Big>(in, n, dst);
        return;
    }
    const bool is_unsigned = f.kind == SampleKind::UInt;
    const float scale = static_cast<float>(full_scale(f));
    switch (f.storage_bits) {
        case 8:
            if (is_unsigned) round_out_small<uint8_t, Big>(in, n, scale, true, f.bits, dst);
            else round_out_small<int8_t, Big>(in, n, scale, false, f.bits, dst);
            break;
        case 16:
            if (is_unsigned) round_out_small<uint16_t, Big>(in, n, scale, true, f.bits, dst);
            else round_out_small<int16_t, Big>(in, n, scale, false, f.bits, dst);
            break;
        case 32:
            if (is_unsigned) round_out<uint32_t, Big>(in, n, scale, true, f.bits, dst);
            else round_out<int32_t, Big>(in, n, scale, false, f.bits, dst);
            break;
        default:
            if (is_unsigned) round_out<uint64_t, Big>(in, n, scale, true, f.bits, dst);
            else round_out<int64_t, Big>(in, n, scale, false, f.bits, dst);
    }
}

// Signed 12-bit, I and Q in 3 bytes
void decode_packed12(const unsigned char* src, size_t count, float* o) {
    const float scale = static_cast<float>(1.0 / 2048.0);
    size_t i = 0;
#if defined(__AVX2__)
    // Eight samples (24 bytes) a round, as two halves of four (12 bytes, read 16 at a time: the last round reads up to
    // byte 28, so it needs 10 samples there). Each half's bytes are shuffled into 16-bit words, I from bytes (0, 1)
    // and Q from (1, 2) of its sample; I is the low 12 bits (shifted up and back to sign-extend), Q the high 12 (shifted
    // down). Then words -> floats, times 1/2048: the same exact products as the loop below
    const __m256i pick = _mm256_setr_epi8(0, 1, 1, 2, 3, 4, 4, 5, 6, 7, 7, 8, 9, 10, 10, 11,
                                          0, 1, 1, 2, 3, 4, 4, 5, 6, 7, 7, 8, 9, 10, 10, 11);
    const __m256 s = _mm256_set1_ps(scale);
    for (; i + 10 <= count; i += 8) {
        const unsigned char* b = src + 3 * i;
        const __m256i raw = _mm256_inserti128_si256(
            _mm256_castsi128_si256(_mm_loadu_si128(reinterpret_cast<const __m128i*>(b))),
            _mm_loadu_si128(reinterpret_cast<const __m128i*>(b + 12)), 1);
        const __m256i w = _mm256_shuffle_epi8(raw, pick);
        const __m256i iq = _mm256_blend_epi16(_mm256_srai_epi16(_mm256_slli_epi16(w, 4), 4), _mm256_srai_epi16(w, 4), 0xAA);
        const __m256 lo = _mm256_mul_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_castsi256_si128(iq))), s);
        const __m256 hi = _mm256_mul_ps(_mm256_cvtepi32_ps(_mm256_cvtepi16_epi32(_mm256_extracti128_si256(iq, 1))), s);
        _mm256_storeu_ps(o + 2 * i, lo);
        _mm256_storeu_ps(o + 2 * i + 8, hi);
    }
#endif
    for (; i < count; ++i) {
        const unsigned char* b = src + 3 * i;
        int iv = b[0] | ((b[1] & 0x0F) << 8);
        int qv = (b[1] >> 4) | (b[2] << 4);
        iv = (iv ^ 0x800) - 0x800;
        qv = (qv ^ 0x800) - 0x800;
        o[2 * i] = static_cast<float>(iv) * scale;
        o[2 * i + 1] = static_cast<float>(qv) * scale;
    }
}

void encode_packed12(const float* x, size_t count, unsigned char* dst) {
    for (size_t i = 0; i < count; ++i) {
        int c[2];
        for (int k = 0; k < 2; ++k) {   // clamp, then round to even (see round_out_small)
            float y = x[2 * i + k] * 2048.0f;
            y = y > -2048.0f ? y : -2048.0f;   // NaN -> -2048
            y = y < 2047.0f ? y : 2047.0f;
            y = (y + 12582912.0f) - 12582912.0f;
            c[k] = static_cast<int>(y) & 0x0FFF;
        }
        unsigned char* b = dst + 3 * i;
        b[0] = static_cast<unsigned char>(c[0] & 0xFF);
        b[1] = static_cast<unsigned char>((c[0] >> 8) | ((c[1] & 0x0F) << 4));
        b[2] = static_cast<unsigned char>(c[1] >> 4);
    }
}

// Signed 4-bit, I and Q in one byte: I in the high nibble, Q in the low (as the ci4 file format)
void decode_packed4(const unsigned char* src, size_t count, float* o) {
    const float scale = 1.0f / 8.0f;
    for (size_t i = 0; i < count; ++i) {
        const int b = src[i];
        o[2 * i] = static_cast<float>(((b >> 4) ^ 0x8) - 0x8) * scale;
        o[2 * i + 1] = static_cast<float>(((b & 0x0F) ^ 0x8) - 0x8) * scale;
    }
}

void encode_packed4(const float* x, size_t count, unsigned char* dst) {
    for (size_t i = 0; i < count; ++i) {
        int c[2];
        for (int k = 0; k < 2; ++k) {   // clamp, then round to even (see round_out_small)
            float y = x[2 * i + k] * 8.0f;
            y = y > -8.0f ? y : -8.0f;   // NaN -> -8
            y = y < 7.0f ? y : 7.0f;
            y = (y + 12582912.0f) - 12582912.0f;
            c[k] = static_cast<int>(y) & 0x0F;
        }
        dst[i] = static_cast<unsigned char>((c[0] << 4) | c[1]);
    }
}

// ---- the table's three ---- //
void decode(const SampleFormat& f, const unsigned char* src, size_t count, float* o) {
    if (f.packed) {
        if (f.bits == 4) decode_packed4(src, count, o);
        else decode_packed12(src, count, o);
    } else if (f.big_endian) {
        decode_plain<true>(f, src, count, o);
    } else {
        decode_plain<false>(f, src, count, o);
    }
}

void encode(const SampleFormat& f, const float* x, size_t count, unsigned char* dst) {
    if (f.packed) {
        if (f.bits == 4) encode_packed4(x, count, dst);
        else encode_packed12(x, count, dst);
    } else if (f.big_endian) {
        encode_plain<true>(f, x, count, dst);
    } else {
        encode_plain<false>(f, x, count, dst);
    }
}

// (a format the caller checked: an integer of 8 or 16 bits, not packed)
size_t outside(const SampleFormat& f, const float* x, size_t count) {
    const bool is_unsigned = f.kind == SampleKind::UInt;
    const float scale = static_cast<float>(full_scale(f));
    if (f.storage_bits == 8)
        return is_unsigned ? outside_small<uint8_t>(x, 2 * count, scale, true, f.bits)
                           : outside_small<int8_t>(x, 2 * count, scale, false, f.bits);
    return is_unsigned ? outside_small<uint16_t>(x, 2 * count, scale, true, f.bits)
                       : outside_small<int16_t>(x, 2 * count, scale, false, f.bits);
}

}  // namespace

}  // namespace HW_LOOPS

#if defined(__AVX2__)
const Convert HW_LOOPS_TABLE = {true, HW_LOOPS::decode, HW_LOOPS::encode, HW_LOOPS::outside};
#else
const Convert HW_LOOPS_TABLE = {false, HW_LOOPS::decode, HW_LOOPS::encode, HW_LOOPS::outside};
#endif

}  // namespace hw
