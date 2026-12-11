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

// What one build of kernel.inl gives. x, out: complex as interleaved re, im; work: 4 n numbers (best at a cache line)
struct Kernels {
    bool avx2;   // built with AVX2
    void (*single)(const View<float>&, const float* x, bool inverse, float scale, float* work, float* out);
    void (*wide)(const View<double>&, const double* x, bool inverse, double scale, double* work, double* out);
};

extern const Kernels kernels_generic, kernels_avx2;   // (the two builds the caller compiles: see fft.hpp)

}  // namespace fft
}  // namespace pysdrlib
