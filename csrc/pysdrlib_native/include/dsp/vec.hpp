// The DDC's inner loops on interleaved I/Q floats, 4 lanes at a time where the CPU has them as its baseline (SSE on x86-64,
// NEON on 64-bit ARM; elsewhere plain loops). No run-time choice: what is here needs nothing the platform doesn't
// have (wider AVX2 would need its own build: see the conversion's)
#pragma once

#include <cstddef>

#if defined(__SSE__) || defined(_M_X64) || (defined(_M_IX86_FP) && _M_IX86_FP >= 1)
#include <xmmintrin.h>
#define PYSDRLIB_VEC_SSE 1
#elif defined(__ARM_NEON) || defined(__aarch64__) || defined(_M_ARM64)
#include <arm_neon.h>
#define PYSDRLIB_VEC_NEON 1
#endif

namespace hw::dsp::vec {

// dst[i] = a[i] * b[i], `n` complex numbers each (dst may be a)
inline void cmul(float* dst, const float* a, const float* b, size_t n) {
    size_t i = 0;
#if defined(PYSDRLIB_VEC_SSE)
    const __m128 sign = _mm_set_ps(0.0f, -0.0f, 0.0f, -0.0f);   // negates the real parts of the products' second terms
    for (; i + 2 <= n; i += 2) {
        const __m128 x = _mm_loadu_ps(a + 2 * i), y = _mm_loadu_ps(b + 2 * i);
        const __m128 yr = _mm_shuffle_ps(y, y, _MM_SHUFFLE(2, 2, 0, 0)), yi = _mm_shuffle_ps(y, y, _MM_SHUFFLE(3, 3, 1, 1));
        const __m128 xs = _mm_shuffle_ps(x, x, _MM_SHUFFLE(2, 3, 0, 1));
        _mm_storeu_ps(dst + 2 * i, _mm_add_ps(_mm_mul_ps(x, yr), _mm_xor_ps(_mm_mul_ps(xs, yi), sign)));
    }
#elif defined(PYSDRLIB_VEC_NEON)
    for (; i + 4 <= n; i += 4) {
        const float32x4x2_t x = vld2q_f32(a + 2 * i), y = vld2q_f32(b + 2 * i);
        float32x4x2_t r;
        r.val[0] = vmlsq_f32(vmulq_f32(x.val[0], y.val[0]), x.val[1], y.val[1]);
        r.val[1] = vmlaq_f32(vmulq_f32(x.val[1], y.val[0]), x.val[0], y.val[1]);
        vst2q_f32(dst + 2 * i, r);
    }
#endif
    for (; i < n; i++) {
        const float xr = a[2 * i], xi = a[2 * i + 1], yr = b[2 * i], yi = b[2 * i + 1];
        dst[2 * i] = xr * yr - xi * yi;
        dst[2 * i + 1] = xi * yr + xr * yi;
    }
}

// dst[i] = a[i] * (cr + i ci) (dst may be a)
inline void cmul_const(float* dst, const float* a, float cr, float ci, size_t n) {
    size_t i = 0;
#if defined(PYSDRLIB_VEC_SSE)
    const __m128 sign = _mm_set_ps(0.0f, -0.0f, 0.0f, -0.0f), vr = _mm_set1_ps(cr), vi = _mm_set1_ps(ci);
    for (; i + 2 <= n; i += 2) {
        const __m128 x = _mm_loadu_ps(a + 2 * i);
        const __m128 xs = _mm_shuffle_ps(x, x, _MM_SHUFFLE(2, 3, 0, 1));
        _mm_storeu_ps(dst + 2 * i, _mm_add_ps(_mm_mul_ps(x, vr), _mm_xor_ps(_mm_mul_ps(xs, vi), sign)));
    }
#elif defined(PYSDRLIB_VEC_NEON)
    const float32x4_t vr = vdupq_n_f32(cr), vi = vdupq_n_f32(ci);
    for (; i + 4 <= n; i += 4) {
        const float32x4x2_t x = vld2q_f32(a + 2 * i);
        float32x4x2_t r;
        r.val[0] = vmlsq_f32(vmulq_f32(x.val[0], vr), x.val[1], vi);
        r.val[1] = vmlaq_f32(vmulq_f32(x.val[1], vr), x.val[0], vi);
        vst2q_f32(dst + 2 * i, r);
    }
#endif
    for (; i < n; i++) {
        const float xr = a[2 * i], xi = a[2 * i + 1];
        dst[2 * i] = xr * cr - xi * ci;
        dst[2 * i + 1] = xi * cr + xr * ci;
    }
}

// The sum over `count` floats (a multiple of 8) of (a + mu (b - a)) * w, the even-indexed and the odd-indexed apart: for
// I/Q samples w and the coefficients each twice (one per component), the filter's output between two phases of its table
inline void interp_dot(const float* a, const float* b, float mu, const float* w, size_t count, float& even, float& odd) {
    size_t i = 0;
    float e = 0, o = 0;
#if defined(PYSDRLIB_VEC_SSE)
    const __m128 m = _mm_set1_ps(mu);
    __m128 s0 = _mm_setzero_ps(), s1 = _mm_setzero_ps();
    for (; i + 8 <= count; i += 8) {
        const __m128 a0 = _mm_loadu_ps(a + i), a1 = _mm_loadu_ps(a + i + 4);
        const __m128 c0 = _mm_add_ps(a0, _mm_mul_ps(m, _mm_sub_ps(_mm_loadu_ps(b + i), a0)));
        const __m128 c1 = _mm_add_ps(a1, _mm_mul_ps(m, _mm_sub_ps(_mm_loadu_ps(b + i + 4), a1)));
        s0 = _mm_add_ps(s0, _mm_mul_ps(c0, _mm_loadu_ps(w + i)));
        s1 = _mm_add_ps(s1, _mm_mul_ps(c1, _mm_loadu_ps(w + i + 4)));
    }
    alignas(16) float lanes[4];
    _mm_store_ps(lanes, _mm_add_ps(s0, s1));
    e = lanes[0] + lanes[2];
    o = lanes[1] + lanes[3];
#elif defined(PYSDRLIB_VEC_NEON)
    const float32x4_t m = vdupq_n_f32(mu);
    float32x4_t s0 = vdupq_n_f32(0), s1 = vdupq_n_f32(0);
    for (; i + 8 <= count; i += 8) {
        const float32x4_t a0 = vld1q_f32(a + i), a1 = vld1q_f32(a + i + 4);
        const float32x4_t c0 = vmlaq_f32(a0, m, vsubq_f32(vld1q_f32(b + i), a0));
        const float32x4_t c1 = vmlaq_f32(a1, m, vsubq_f32(vld1q_f32(b + i + 4), a1));
        s0 = vmlaq_f32(s0, c0, vld1q_f32(w + i));
        s1 = vmlaq_f32(s1, c1, vld1q_f32(w + i + 4));
    }
    float lanes[4];
    vst1q_f32(lanes, vaddq_f32(s0, s1));
    e = lanes[0] + lanes[2];
    o = lanes[1] + lanes[3];
#endif
    for (; i < count; i += 2) {
        e += (a[i] + mu * (b[i] - a[i])) * w[i];
        o += (a[i + 1] + mu * (b[i + 1] - a[i + 1])) * w[i + 1];
    }
    even = e;
    odd = o;
}

}  // namespace hw::dsp::vec
