// The FFT's plain types, all the kernel (kernel.inl) shares with its callers: no C++ library header here, for the files
// compiled with another instruction set. Use fft.hpp.
#pragma once

namespace pysdrlib {
namespace fft {

constexpr int MAX_PASSES = 40;

// A length's plan, as the kernel reads it (fft.hpp's Plan makes and owns it)
template <class T> struct View {
    long long n;                       // points
    int passes;                        // of the n/8-point transform of each lane
    unsigned char radix[MAX_PASSES];   // 2, 3, 4, 5 or 8
    const T* tw;                       // for each pass but the last: (w^p, ..., w^(radix-1)p) as re, im, p < m/radix
    const T* join;                     // for each eight k: for l = 1 .. 7, eight cosines and eight sines of -2 pi l k/n
};

// A real length's plan: the n/2-point complex one, and the turns that take its result apart
template <class T> struct RealView {
    View<T> half;       // n/2 points
    const T* turns;     // for each eight k from 1: eight cosines and eight sines of -2 pi k/n (to k = n/2 - 1, and past)
};

// What one build of kernel.inl gives. x, out: complex as interleaved re, im; work: 4 n numbers (best at a cache line)
struct Kernels {
    bool avx2;   // built with AVX2
    void (*single)(const View<float>&, const float* x, bool inverse, float scale, float* work, float* out);
    void (*wide)(const View<double>&, const double* x, bool inverse, double scale, double* work, double* out);
    // x: n real; out: the n/2 + 1 complex bins from 0 Hz up; work: 3 n numbers
    void (*real_single)(const RealView<float>&, const float* x, float scale, float* work, float* out);
    void (*real_wide)(const RealView<double>&, const double* x, double scale, double* work, double* out);
};

extern const Kernels kernels_generic, kernels_avx2;   // (the two builds the caller compiles: see fft.hpp)

}  // namespace fft
}  // namespace pysdrlib
