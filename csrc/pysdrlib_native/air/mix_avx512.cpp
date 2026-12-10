// The air's mixing loops for AVX-512 (F, DQ, BW, VL: the build gives this file those flags on x86-64): mix_loops.inl
#if defined(__AVX512F__) && defined(__AVX512DQ__) && defined(__AVX512BW__) && defined(__AVX512VL__)
#define HW_AIR_WIDE 1
#endif
#define HW_AIR_LOOPS avx512
#define HW_AIR_TABLE air_avx512
#include "air/mix_loops.inl"
