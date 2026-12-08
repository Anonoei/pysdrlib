// The conversion's loops for AVX2 (the build gives this file, and no other, the AVX2 flag on x86-64): loops.inl
#define HW_LOOPS avx2
#define HW_LOOPS_TABLE convert_avx2
#include "convert/loops.inl"
