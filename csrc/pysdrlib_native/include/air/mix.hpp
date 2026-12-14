// What a receiver hears of one transmitter in the air (pysdrlib.air.channel.RxChannel.receive), a sample at a time:
// where each sample was sent from, the transmitter's stream read there (a windowed sinc of TAPS samples), the carrier
// as it arrives (the transmitter's, delayed, against the receiver's oscillator), and free-space loss. Pure functions of
// their arguments, so any number run at once with the GIL released. The loops are mix_loops.inl, built for any CPU, with
// AVX2 and with AVX-512 (air/mix_*.cpp); `kernels` picks one when first used, and every build gives the same bits.
#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>

#include "pysdrlib/convert/cpu.hpp"

namespace air {

using cfloat = std::complex<float>;

constexpr int TAPS = 8;        // the interpolator's length: pysdrlib.air.settings.link.INTERP_TAPS
constexpr int PHASES = 1024;   // fractions of a sample it is tabulated at (the delay is held to 1/2048 of a sample)

// The parameters (a float64 array of this layout; see RxChannel._pair)
enum : int {
    ELAPSED, RATE, BASE, WALL_INDEX, RATE_TX, DELAY, DELAY_RATE, LIGHT, PLACED, DF, F_TX, GAIN, PATH_LOSS,
    TX_POS, TX_VEL = TX_POS + 3, RX_POS = TX_VEL + 3, RX_VEL = RX_POS + 3, COUNT = RX_VEL + 3
};

struct Table {
    float w[PHASES + 1][TAPS];
    Table();
};

// These are defined once, in mix_base.cpp (built for any CPU): the loops of the wider builds are compiled with
// instructions another CPU lacks, and an inline function they emitted could be the copy the linker keeps for everyone
const Table& table();

// The vector from the receiver to the transmitter at time t is c0 + c1 t, per axis
struct Line {
    double c0[3], c1[3];
};

Line line_of(const double* p);

// One sample's time of travel (tau), its distance, and where in the transmitter's stream it was sent
struct Path {
    double t, dist, tau, u;
};

Path path_at(const double* p, const Line& l, int64_t k);

// The least and greatest stream index a block of n samples reads, and whether any of it is delayed. The path is a
// smooth function of time (a distance changes at less than the speed of light), so its ends and middle say it all
void range(const double* p, int64_t n, double& lo, double& hi, bool& delayed);

// One build of the loops (mix_loops.inl)
struct Kernels {
    bool built;   // compiled for the instruction set it is named for (false: the file was built without its flag)
    // out[0..n) += what the stream `buf` (len samples, the first at stream index k0) gives each sample. nearest: nothing
    // is delayed and the rates are equal, so each takes the nearest sample (the stream's own grid, exact)
    void (*mix)(cfloat* out, int64_t n, const cfloat* buf, int64_t len, int64_t k0, const double* p, bool nearest);
    // out[k] *= exp(2 pi i (cyc0 + freq s + rate s^2 / 2)), s = k / fs
    void (*rotate)(cfloat* out, int64_t n, double cyc0, double freq, double rate, double fs);
    // out[k] += amp exp(2 pi i cycles (first + k)): a tone, its phase wrapped to a cycle in float64 (exact for any index)
    void (*tone_add)(cfloat* out, int64_t n, double first, double cycles, float amp);
    // out[k] += sigma (a + i b), a and b standard normal: counter-based (a pure function of the key and the sample's
    // counter, so the same bits for any block size, build and thread). key: 4 words
    void (*noise_add)(cfloat* out, int64_t n, const uint32_t* key, uint64_t counter, float sigma);
    // out[k] *= exp(i theta_k), theta_k = theta0 + (the running sum of step * a standard normal): a Wiener process.
    // Returns the phase at the end, in [0, 2 pi)
    double (*phase_walk)(cfloat* out, int64_t n, double theta0, double step, const uint32_t* key, uint64_t counter);
    // A receiver's flaws, in order: out = x scale (+ leak) (compressed by a p1db: a2 = a^2, 0: none) (minus its third
    // order, divisor oip3, 0: none) (+ dc)
    void (*flaws)(cfloat* out, const cfloat* x, int64_t n, cfloat scale, bool has_leak, float leak, float a2, float oip3,
                  bool has_dc, cfloat dc);
    // out[k] limited to +-1 in each of I and Q (an ADC's range)
    void (*clip)(cfloat* out, int64_t n);
};

extern const Kernels air_generic, air_avx2, air_avx512;

// The build of level `level` this CPU can run (the widest it has when `level` is wider than that)
inline const Kernels& kernels(hw::Simd level) {
#if defined(HW_X86)
    if (level >= hw::Simd::avx512 && hw::cpu().avx512 && air_avx512.built) return air_avx512;
    if (level >= hw::Simd::avx2 && hw::cpu().avx2 && air_avx2.built) return air_avx2;
#endif
    return air_generic;
}

inline const Kernels& kernels() {
    static const Kernels& k = kernels(hw::simd_level());
    return k;
}

inline const char* kernel_name(const Kernels& k) {
    return &k == &air_avx512 ? "avx512" : &k == &air_avx2 ? "avx2" : "generic";
}

}  // namespace air
