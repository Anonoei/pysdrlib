// What this CPU has and which build of the conversion's loops it runs (convert/loops.inl), as RPPS's simd/cpu.hpp.
// PYSDRLIB_SIMD=generic|avx2|avx512 in the environment caps the level (never raises it past the CPU's), to compare the builds.
#pragma once

#include <cstdlib>
#include <cstring>
#include <initializer_list>

#if (defined(__x86_64__) || defined(_M_X64)) && !defined(HW_NO_SIMD)   // (-DHW_NO_SIMD: the portable loops only)
#define HW_X86 1
#if defined(_MSC_VER)
#include <intrin.h>
#include <immintrin.h>
#endif
#endif

// A function compiled for a wider instruction set than the build's (GCC and Clang): HW_TARGET("avx2,fma") before the
// definition. MSVC has no such attribute (a file is built with /arch:AVX2 instead): it expands to nothing there
#if defined(__GNUC__) || defined(__clang__)
#define HW_TARGET(features) __attribute__((target(features)))
#else
#define HW_TARGET(features)
#endif

namespace hw {

struct Cpu {
    bool avx2 = false;     // (and the operating system saves its registers)
    bool avx512 = false;   // F, DQ, BW and VL, and the registers saved
};

inline const Cpu& cpu() {
    static const Cpu c = [] {
        Cpu r;
#if defined(HW_X86) && (defined(__GNUC__) || defined(__clang__))
        __builtin_cpu_init();
        r.avx2 = __builtin_cpu_supports("avx2");
        r.avx512 = r.avx2 && __builtin_cpu_supports("avx512f") && __builtin_cpu_supports("avx512dq") &&
                   __builtin_cpu_supports("avx512bw") && __builtin_cpu_supports("avx512vl");
#elif defined(HW_X86)
        int leaf0[4], leaf1[4], leaf7[4];
        __cpuid(leaf0, 0);
        if (leaf0[0] >= 7) {
            __cpuid(leaf1, 1);
            __cpuidex(leaf7, 7, 0);
            const bool avx = (leaf1[2] & (1 << 28)) && (leaf1[2] & (1 << 27));   // AVX, and the OS keeps registers (XSAVE)
            const unsigned long long xcr = avx ? _xgetbv(0) : 0;
            r.avx2 = (xcr & 6) == 6 && (leaf7[1] & (1 << 5));
            const int need512 = (1 << 16) | (1 << 17) | (1 << 30) | (1 << 31);   // F, DQ, BW, VL
            r.avx512 = r.avx2 && (xcr & 0xE6) == 0xE6 && (leaf7[1] & need512) == need512;
        }
#endif
        return r;
    }();
    return c;
}

enum class Simd { generic = 0, avx2 = 1, avx512 = 2 };

inline const char* simd_name(Simd s) { return s == Simd::avx512 ? "avx512" : s == Simd::avx2 ? "avx2" : "generic"; }

// A cap for the calls the calling thread makes while a SimdCap lives (a call's own `simd=`: no process-wide setting),
// on top of PYSDRLIB_SIMD's. Read where a call picks its kernel, on the calling thread
inline Simd& simd_call_cap() {
    thread_local Simd cap = Simd::avx512;
    return cap;
}
struct SimdCap {
    Simd before;
    explicit SimdCap(Simd cap) : before(simd_call_cap()) { if (cap < before) simd_call_cap() = cap; }
    ~SimdCap() { simd_call_cap() = before; }
    SimdCap(const SimdCap&) = delete;
    SimdCap& operator=(const SimdCap&) = delete;
};

// The widest level the CPU has, capped by the environment variable `env_var` names (default PYSDRLIB_SIMD: pysdrlib's own
// kernels; a program with kernels of its own passes its own variable, which pysdrlib's never caps). The value is generic,
// avx2 or avx512; another value caps nothing (pysdrlib.base.convert warns of it): the first conversion may be on a driver's
// streaming thread, where an exception would end the process
inline Simd simd_level(const char* env_var = "PYSDRLIB_SIMD") {
    Simd has = cpu().avx512 ? Simd::avx512 : cpu().avx2 ? Simd::avx2 : Simd::generic;
    if (simd_call_cap() < has) has = simd_call_cap();
    const char* env = env_var ? std::getenv(env_var) : nullptr;
    if (!env || !*env) return has;
    for (const Simd s : {Simd::generic, Simd::avx2, Simd::avx512})
        if (!std::strcmp(env, simd_name(s))) return s < has ? s : has;
    return has;
}

}  // namespace hw
