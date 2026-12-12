// pysdrlib's FFT: complex transforms in single or double precision, of n = 8 M points with M of no prime factors but 2, 3
// and 5 (64, 96, 120, 8192, 8640...). Fast on AVX2, built for any CPU too. Shared with programs that build their own C++
// extension (RPPS): add `pysdrlib.get_include()` to the include directories, and compile the kernel twice, each a file of
// two defines and an include:
//
//     // fft_generic.cpp (no instruction set flags)         // fft_avx2.cpp (-mavx2, or MSVC's /arch:AVX2, on x86-64 only)
//     #define PYSDRLIB_FFT_BUILD generic                   #define PYSDRLIB_FFT_BUILD avx2
//     #define PYSDRLIB_FFT_TABLE kernels_generic           #define PYSDRLIB_FFT_TABLE kernels_avx2
//     #include "pysdrlib/fft/kernel.inl"                   #include "pysdrlib/fft/kernel.inl"
//
// (Elsewhere than x86-64 compile both with no flags.) Both with -ffp-contract=off, and they give the same bits. Then:
//
//     const pysdrlib::fft::Plan<float> plan(8192);                       // once a length; usable by any thread
//     pysdrlib::fft::transform(have_avx2 ? pysdrlib::fft::kernels_avx2 : pysdrlib::fft::kernels_generic,
//                              plan, x, inverse, scale, work, out);     // x, out: n complex as re, im; work: 4 n
//
// Real samples: `RealPlan` and `transform_real` below (forward only), for n twice a size above.
//
// Neither direction scales by itself: `scale` multiplies the result (1/n makes the inverse numpy's). `out` may be `x`.
// `work` is the caller's, one a thread, best aligned to 64 bytes. Whether the CPU has AVX2 is the caller's to find out.
#pragma once

#include <cmath>
#include <stdexcept>
#include <vector>

#include "pysdrlib/fft/table.hpp"

namespace pysdrlib {
namespace fft {

// Whether the FFT does `n` points
inline bool fits(long long n) {
    if (n < 8 || n % 8) return false;
    n /= 8;
    for (long long f : {2, 3, 5})
        while (n % f == 0) n /= f;
    return n == 1;
}

// A length's twiddles and passes, made once and then only read
template <class T> class Plan {
public:
    explicit Plan(long long n) {
        if (!fits(n)) throw std::invalid_argument("no FFT of that size");
        view_.n = n;
        view_.passes = 0;
        long long M = n / 8, twos = 0;
        for (int f : {3, 5})
            while (M % f == 0) add(f), M /= f;
        while (M % 2 == 0) twos++, M /= 2;
        for (long long left = twos; left > 0;) {   // fours, ending in an eight or a two when the power is odd
            const int bits = left == 3 ? 3 : left == 1 ? 1 : 2;
            add(1 << bits);
            left -= bits;
        }
        const double turn = -6.283185307179586;
        long long m = n / 8;
        for (int i = 0; i + 1 < view_.passes; i++) {
            const int r = view_.radix[i];
            for (long long p = 0; p < m / r; p++)
                for (int k = 1; k < r; k++) {
                    const double a = turn * static_cast<double>(k * p) / static_cast<double>(m);
                    tw_.push_back(static_cast<T>(std::cos(a)));
                    tw_.push_back(static_cast<T>(std::sin(a)));
                }
            m /= r;
        }
        M = n / 8;
        join_.resize(static_cast<size_t>((M + 7) / 8) * 7 * 16);
        T* j = join_.data();
        for (long long k = 0; k < M; k += 8)
            for (long long l = 1; l < 8; l++, j += 16)
                for (int v = 0; v < 8; v++) {
                    const double a = turn * static_cast<double>(l * (k + v)) / static_cast<double>(n);
                    j[v] = static_cast<T>(std::cos(a));
                    j[8 + v] = static_cast<T>(std::sin(a));
                }
        view_.tw = tw_.data();
        view_.join = join_.data();
    }

    Plan(const Plan&) = delete;   // (the view points into the vectors: a move keeps them where they are, a copy not)
    Plan& operator=(const Plan&) = delete;
    Plan(Plan&&) = default;
    Plan& operator=(Plan&&) = default;

    long long size() const { return view_.n; }
    const View<T>& view() const { return view_; }

private:
    void add(int radix) { view_.radix[view_.passes++] = static_cast<unsigned char>(radix); }

    View<T> view_{};
    std::vector<T> tw_, join_;
};

// Whether the real transform does `n` points
inline bool fits_real(long long n) { return n % 2 == 0 && fits(n / 2); }

// A real length's plan (n: 16, 32, 48... : twice a complex one)
template <class T> class RealPlan {
public:
    explicit RealPlan(long long n) : half_(fits_real(n) ? n / 2 : 0), n_(n) {
        const double turn = -6.283185307179586;
        turns_.resize(static_cast<size_t>((n / 2 + 6) / 8) * 16);
        T* t = turns_.data();
        for (long long k = 1; k < n / 2; k += 8, t += 16)
            for (int v = 0; v < 8; v++) {
                const double a = turn * static_cast<double>(k + v) / static_cast<double>(n);
                t[v] = static_cast<T>(std::cos(a));
                t[8 + v] = static_cast<T>(std::sin(a));
            }
    }

    long long size() const { return n_; }
    RealView<T> view() const { return {half_.view(), turns_.data()}; }

private:
    Plan<T> half_;
    long long n_;
    std::vector<T> turns_;
};

// The transform of `plan.size()` real samples: `out` gets the n/2 + 1 complex bins from 0 Hz to half the sample rate (the
// rest mirror them), `scale` times; `work`: 3 n numbers. `out` may be `x` if it holds n + 2 numbers. (Forward only)
inline void transform_real(const Kernels& k, const RealPlan<float>& plan, const float* x, float scale, float* work,
                           float* out) {
    k.real_single(plan.view(), x, scale, work, out);
}
inline void transform_real(const Kernels& k, const RealPlan<double>& plan, const double* x, double scale, double* work,
                           double* out) {
    k.real_wide(plan.view(), x, scale, work, out);
}

inline void transform(const Kernels& k, const Plan<float>& plan, const float* x, bool inverse, float scale, float* work,
                      float* out) {
    k.single(plan.view(), x, inverse, scale, work, out);
}
inline void transform(const Kernels& k, const Plan<double>& plan, const double* x, bool inverse, double scale, double* work,
                      double* out) {
    k.wide(plan.view(), x, inverse, scale, work, out);
}

}  // namespace fft
}  // namespace pysdrlib
