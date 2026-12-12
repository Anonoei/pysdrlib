// The air's mixing loops for AVX2 (the build gives this file the AVX2 flag on x86-64): mix_loops.inl
#if defined(__AVX2__)
#define HW_AIR_WIDE 1
#endif
#define HW_AIR_LOOPS avx2
#define HW_AIR_TABLE air_avx2
#include "air/mix_loops.inl"
