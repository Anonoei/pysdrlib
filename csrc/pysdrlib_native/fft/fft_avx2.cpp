// The FFT's kernel for AVX2 (the build gives this file the AVX2 flag on x86-64): pysdrlib/fft/kernel.inl
#define PYSDRLIB_FFT_BUILD avx2
#define PYSDRLIB_FFT_TABLE kernels_avx2
#include "pysdrlib/fft/kernel.inl"
