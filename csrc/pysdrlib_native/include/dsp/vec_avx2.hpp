// The DDC's filter and mixer loops with AVX2 (vec.hpp has the baseline ones): compiled by themselves with the AVX2 flag
// (csrc/pysdrlib_native/dsp/vec_avx2.cpp), and called only where the CPU has it
#pragma once

#include <cstddef>

namespace hw::dsp::vec {

// dst[i] = a[i] * b[i], `n` complex numbers each (dst may be a)
void avx2_cmul(float* dst, const float* a, const float* b, size_t n);
// dst[i] = a[i] * b[i] * (cr + i ci)
void avx2_cmul_turned(float* dst, const float* a, const float* b, float cr, float ci, size_t n);

}  // namespace hw::dsp::vec
