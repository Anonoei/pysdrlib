// include/dsp/vec_avx2.hpp. Only intrinsics and plain loops: an inline function of a library header compiled here with
// AVX2 could be the copy the linker keeps for everyone. (Built without the flag on other platforms, where nothing calls it)
#include "dsp/vec_avx2.hpp"

#if defined(__AVX2__)
#include <immintrin.h>
#endif

namespace hw::dsp::vec {

#if defined(__AVX2__)
namespace {
// four complex products x y
inline __m256 product(__m256 x, __m256 y) {
    return _mm256_addsub_ps(_mm256_mul_ps(x, _mm256_moveldup_ps(y)),
                            _mm256_mul_ps(_mm256_permute_ps(x, 0xB1), _mm256_movehdup_ps(y)));
}
}  // namespace
#endif

void avx2_cmul(float* dst, const float* a, const float* b, size_t n) {
    size_t i = 0;
#if defined(__AVX2__)
    for (; i + 4 <= n; i += 4)
        _mm256_storeu_ps(dst + 2 * i, product(_mm256_loadu_ps(a + 2 * i), _mm256_loadu_ps(b + 2 * i)));
#endif
    for (; i < n; i++) {
        const float xr = a[2 * i], xi = a[2 * i + 1], yr = b[2 * i], yi = b[2 * i + 1];
        dst[2 * i] = xr * yr - xi * yi;
        dst[2 * i + 1] = xi * yr + xr * yi;
    }
}

void avx2_cmul_turned(float* dst, const float* a, const float* b, float cr, float ci, size_t n) {
    size_t i = 0;
#if defined(__AVX2__)
    const __m256 c = _mm256_setr_ps(cr, ci, cr, ci, cr, ci, cr, ci);
    for (; i + 4 <= n; i += 4)
        _mm256_storeu_ps(dst + 2 * i, product(product(_mm256_loadu_ps(a + 2 * i), _mm256_loadu_ps(b + 2 * i)), c));
#endif
    for (; i < n; i++) {
        const float xr = a[2 * i], xi = a[2 * i + 1], yr = b[2 * i], yi = b[2 * i + 1];
        const float pr = xr * yr - xi * yi, pi = xi * yr + xr * yi;
        dst[2 * i] = pr * cr - pi * ci;
        dst[2 * i + 1] = pi * cr + pr * ci;
    }
}

}  // namespace hw::dsp::vec
