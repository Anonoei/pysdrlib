// The air's loops (mix.hpp): its mixing, and the signal's tones, noise and receiver flaws the simulated radios add, built once for each instruction set: HW_AIR_LOOPS names the build and HW_AIR_TABLE its table.
// A block is made in chunks, a stage at a time (where each sample came from; what the stream gave it; the carrier; the sum),
// each a plain loop over arrays the compiler vectorises for whatever instructions it was told it may use. As convert/loops.inl:
// only plain loops over raw pointers and C library calls, and no multiply fused with an add (-ffp-contract=off), so every
// build gives the same bits; no -ffast-math either (the order the taps are added in is written out below, and kept).
#include "air/mix.hpp"

#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

namespace air {
namespace HW_AIR_LOOPS {
namespace {

constexpr int CHUNK = 512;   // samples a stage works on at once (its arrays stay in the cache)
constexpr int PAD = 16;      // zeros either side of the stream's samples, so a tap never reads outside them

// sin and cos of 2 pi x (x in cycles), as floats, to 1e-7: reduced to an octant and a polynomial (Cephes sinf/cosf)
inline void sincos_cycles(const float* x, int n, float* s, float* c) {
    for (int k = 0; k < n; ++k) {
        const float r = x[k] - floorf(x[k] + 0.5f);          // [-0.5, 0.5]
        const float q = floorf(4.0f * r + 0.5f);              // the quadrant: -2 .. 2
        const float th = (r - 0.25f * q) * 6.2831855f;        // [-pi/4, pi/4]
        const float z = th * th;
        const float sn = th + th * z * (-1.6666654611e-1f + z * (8.3321608736e-3f + z * -1.9515295891e-4f));
        const float cs = 1.0f - 0.5f * z + z * z * (4.166664568298827e-2f + z * (-1.388731625493765e-3f + z * 2.443315711809948e-5f));
        const int qi = (int)q;
        const bool odd = (qi & 1) != 0;
        // sin(2 pi x) = +-S (q even) or +-C (q odd): minus for q = 2, -2, -1; cos(2 pi x) = +-C (even) or +-S (odd): minus for 1, 2, -2
        const float sa = odd ? cs : sn, ca = odd ? sn : cs;
        s[k] = (qi == 2 || qi == -2 || qi == -1) ? -sa : sa;
        c[k] = (qi == 1 || qi == 2 || qi == -2) ? -ca : ca;
    }
}

inline uint32_t fmix(uint32_t h) {
    h ^= h >> 16;
    h *= 0x85ebca6bu;
    h ^= h >> 13;
    h *= 0xc2b2ae35u;
    h ^= h >> 16;
    return h;
}

// ln x for x in (0, 1], to 1e-7 (Cephes logf)
inline float ln_unit(float x) {
    uint32_t bits;
    memcpy(&bits, &x, 4);
    float e = (float)(int32_t)((bits >> 23) & 0xff) - 127.0f;
    const uint32_t mb = (bits & 0x7fffffu) | 0x3f800000u;
    float m;
    memcpy(&m, &mb, 4);
    const bool big = m > 1.41421356f;
    m = big ? m * 0.5f : m;
    e = big ? e + 1.0f : e;
    const float v = m - 1.0f, z = v * v;
    float y = 7.0376836292e-2f;
    y = y * v + -1.1514610310e-1f;
    y = y * v + 1.1676998740e-1f;
    y = y * v + -1.2420140846e-1f;
    y = y * v + 1.4249322787e-1f;
    y = y * v + -1.6668057665e-1f;
    y = y * v + 2.0000714765e-1f;
    y = y * v + -2.4999993993e-1f;
    y = y * v + 3.3333331174e-1f;
    y = y * v * z;
    y += e * -2.12194440e-4f;
    y += -0.5f * z;
    return (v + y) + e * 0.693359375f;
}

// Two standard normals for each of n counters (Box-Muller from two hashes of the counter): a[k], b[k]
inline void normals(const uint32_t* key, uint64_t counter, int n, float* a, float* b) {
    alignas(64) float cyc[CHUNK], r[CHUNK];
    for (int k = 0; k < n; ++k) {
        const uint64_t c = counter + (uint64_t)k;
        const uint32_t lo = (uint32_t)c, hi = (uint32_t)(c >> 32);
        const uint32_t h1 = fmix(fmix(lo ^ key[0]) ^ (hi + key[2]));
        const uint32_t h2 = fmix(fmix(lo + key[1]) + (hi ^ key[3]) * 0x9e3779b1u);
        const float u1 = (float)((h1 >> 8) + 1u) * (1.0f / 16777216.0f);   // (0, 1]
        r[k] = sqrtf(-2.0f * ln_unit(u1));
        cyc[k] = (float)(h2 >> 8) * (1.0f / 16777216.0f);                    // [0, 1)
    }
    alignas(64) float sn[CHUNK], cs[CHUNK];
    sincos_cycles(cyc, n, sn, cs);
    for (int k = 0; k < n; ++k) {
        a[k] = r[k] * cs[k];
        b[k] = r[k] * sn[k];
    }
}

}  // namespace

void mix(cfloat* out, int64_t n, const cfloat* buf, int64_t len, int64_t k0, const double* p, bool nearest) {
    const Table& tab = table();
    const Line line = line_of(p);
    const double inv_light = 1.0 / p[LIGHT];
    const double four_pi = 4.0 * 3.14159265358979323846;
    // The stream as separate real and imaginary parts, with zeros either side
    float* planes = (float*)malloc(sizeof(float) * (size_t)(2 * (len + 2 * PAD)));
    if (!planes) return;
    float* re = planes;
    float* im = planes + (len + 2 * PAD);
    memset(planes, 0, sizeof(float) * (size_t)(2 * (len + 2 * PAD)));
    const float* bf = reinterpret_cast<const float*>(buf);
    for (int64_t i = 0; i < len; ++i) {
        re[PAD + i] = bf[2 * i];
        im[PAD + i] = bf[2 * i + 1];
    }
    const int64_t off = nearest ? (int64_t)floor(path_at(p, line, 0).u - (double)k0 + 0.5) : 0;
    const float g0 = (float)p[GAIN];
    alignas(64) double t[CHUNK], dist[CHUNK], tau[CHUNK], u[CHUNK];
    alignas(64) float sr[CHUNK], si[CHUNK], cyc[CHUNK], sn[CHUNK], cs[CHUNK], gain[CHUNK];
    alignas(64) int32_t at[CHUNK], ph[CHUNK];
    for (int64_t first = 0; first < n; first += CHUNK) {
        const int m = (int)(n - first < CHUNK ? n - first : CHUNK);
        // where each sample came from
        for (int k = 0; k < m; ++k) t[k] = p[ELAPSED] + (double)(first + k) / p[RATE];
        for (int k = 0; k < m; ++k) {
            const double dx = line.c0[0] + line.c1[0] * t[k], dy = line.c0[1] + line.c1[1] * t[k], dz = line.c0[2] + line.c1[2] * t[k];
            dist[k] = sqrt(dx * dx + dy * dy + dz * dz);
        }
        for (int k = 0; k < m; ++k) tau[k] = p[DELAY] + p[DELAY_RATE] * t[k] + dist[k] * inv_light;
        for (int k = 0; k < m; ++k) u[k] = p[WALL_INDEX] + ((p[BASE] + t[k]) - tau[k]) * p[RATE_TX];
        // what the stream gave it
        if (nearest) {
            for (int k = 0; k < m; ++k) {
                const int64_t i = off + first + k;
                sr[k] = (i >= 0 && i < len) ? re[PAD + i] : 0.0f;
                si[k] = (i >= 0 && i < len) ? im[PAD + i] : 0.0f;
            }
        } else {
            const int64_t hi = len + 2 * PAD - TAPS;
            for (int k = 0; k < m; ++k) {
                const double x = u[k] - (double)k0;
                const double fl = floor(x);
                int64_t i = (int64_t)fl + PAD - (TAPS / 2 - 1);
                i = i < 0 ? 0 : (i > hi ? hi : i);
                at[k] = (int32_t)i;
                // (held to the table: x - fl is NaN for a path that isn't finite)
                double f = (x - fl) * PHASES + 0.5;
                f = f > 0.0 ? f : 0.0;
                ph[k] = (int32_t)(f < PHASES ? f : PHASES);
            }
            for (int k = 0; k < m; ++k) {
                const float* w = tab.w[ph[k]];
                const float* a = re + at[k];
                const float* b = im + at[k];
                // (a fixed order of adds: the same bits whatever the vector)
                sr[k] = ((w[0] * a[0] + w[4] * a[4]) + (w[2] * a[2] + w[6] * a[6])) + ((w[1] * a[1] + w[5] * a[5]) + (w[3] * a[3] + w[7] * a[7]));
                si[k] = ((w[0] * b[0] + w[4] * b[4]) + (w[2] * b[2] + w[6] * b[6])) + ((w[1] * b[1] + w[5] * b[5]) + (w[3] * b[3] + w[7] * b[7]));
            }
        }
        // the carrier as it arrives, and the loss
        for (int k = 0; k < m; ++k) {
            double c = p[DF] * t[k] - p[F_TX] * tau[k];
            c -= floor(c);
            cyc[k] = (float)c;
        }
        sincos_cycles(cyc, m, sn, cs);
        if (p[PATH_LOSS] != 0.0) {
            for (int k = 0; k < m; ++k) {
                const double d = dist[k] > 1e-9 ? dist[k] : 1e-9;
                const double l = p[LIGHT] / (four_pi * d * p[F_TX]);
                gain[k] = g0 * (float)(l < 1.0 ? l : 1.0);
            }
        } else {
            for (int k = 0; k < m; ++k) gain[k] = g0;
        }
        // the sum
        float* o = reinterpret_cast<float*>(out + first);
        for (int k = 0; k < m; ++k) {
            o[2 * k] += gain[k] * (sr[k] * cs[k] - si[k] * sn[k]);
            o[2 * k + 1] += gain[k] * (sr[k] * sn[k] + si[k] * cs[k]);
        }
    }
    free(planes);
}

void rotate(cfloat* out, int64_t n, double cyc0, double freq, double rate, double fs) {
    alignas(64) float cyc[CHUNK], sn[CHUNK], cs[CHUNK];
    for (int64_t first = 0; first < n; first += CHUNK) {
        const int m = (int)(n - first < CHUNK ? n - first : CHUNK);
        for (int k = 0; k < m; ++k) {
            const double s = (double)(first + k) / fs;
            double c = cyc0 + freq * s + 0.5 * rate * s * s;
            c -= floor(c);
            cyc[k] = (float)c;
        }
        sincos_cycles(cyc, m, sn, cs);
        float* o = reinterpret_cast<float*>(out + first);
        for (int k = 0; k < m; ++k) {
            const float a = o[2 * k], b = o[2 * k + 1];
            o[2 * k] = a * cs[k] - b * sn[k];
            o[2 * k + 1] = a * sn[k] + b * cs[k];
        }
    }
}

void tone_add(cfloat* out, int64_t n, double first, double cycles, float amp) {
    alignas(64) float cyc[CHUNK], sn[CHUNK], cs[CHUNK];
    for (int64_t at = 0; at < n; at += CHUNK) {
        const int m = (int)(n - at < CHUNK ? n - at : CHUNK);
        for (int k = 0; k < m; ++k) {
            double c = cycles * (first + (double)(at + k));
            c -= floor(c);
            cyc[k] = (float)c;
        }
        sincos_cycles(cyc, m, sn, cs);
        float* o = reinterpret_cast<float*>(out + at);
        for (int k = 0; k < m; ++k) {
            o[2 * k] += amp * cs[k];
            o[2 * k + 1] += amp * sn[k];
        }
    }
}

void noise_add(cfloat* out, int64_t n, const uint32_t* key, uint64_t counter, float sigma) {
    alignas(64) float a[CHUNK], b[CHUNK];
    for (int64_t at = 0; at < n; at += CHUNK) {
        const int m = (int)(n - at < CHUNK ? n - at : CHUNK);
        normals(key, counter + (uint64_t)at, m, a, b);
        float* o = reinterpret_cast<float*>(out + at);
        for (int k = 0; k < m; ++k) {
            o[2 * k] += sigma * a[k];
            o[2 * k + 1] += sigma * b[k];
        }
    }
}

double phase_walk(cfloat* out, int64_t n, double theta0, double step, const uint32_t* key, uint64_t counter) {
    const double two_pi = 2.0 * 3.14159265358979323846;
    alignas(64) float a[CHUNK], b[CHUNK], cyc[CHUNK], sn[CHUNK], cs[CHUNK];
    alignas(64) double theta[CHUNK];
    double acc = theta0;
    for (int64_t at = 0; at < n; at += CHUNK) {
        const int m = (int)(n - at < CHUNK ? n - at : CHUNK);
        normals(key, counter + (uint64_t)at, m, a, b);
        for (int k = 0; k < m; ++k) {   // (a running sum: one after another)
            acc += step * (double)a[k];
            theta[k] = acc;
        }
        for (int k = 0; k < m; ++k) {
            double c = theta[k] / two_pi;
            c -= floor(c);
            cyc[k] = (float)c;
        }
        acc -= floor(acc / two_pi) * two_pi;
        sincos_cycles(cyc, m, sn, cs);
        float* o = reinterpret_cast<float*>(out + at);
        for (int k = 0; k < m; ++k) {
            const float re = o[2 * k], im = o[2 * k + 1];
            o[2 * k] = re * cs[k] - im * sn[k];
            o[2 * k + 1] = re * sn[k] + im * cs[k];
        }
    }
    return acc;
}

void flaws(cfloat* out, const cfloat* x, int64_t n, cfloat scale, bool has_leak, float leak, float a2, float oip3,
           bool has_dc, cfloat dc) {
    const float sr = scale.real(), si = scale.imag(), dr = dc.real(), di = dc.imag();
    const float* in = reinterpret_cast<const float*>(x);
    float* o = reinterpret_cast<float*>(out);
    for (int64_t k = 0; k < n; ++k) {
        const float xr = in[2 * k], xi = in[2 * k + 1];
        float re = xr * sr - xi * si, im = xr * si + xi * sr;
        if (has_leak) re += leak;
        if (a2 != 0.0f) {
            const float m = (re * re + im * im) / a2;
            const float d = sqrtf(sqrtf(1.0f + m * m));
            re /= d;
            im /= d;
        }
        if (oip3 != 0.0f) {
            const float p = (re * re + im * im) / oip3;
            re -= re * p;
            im -= im * p;
        }
        if (has_dc) {
            re += dr;
            im += di;
        }
        o[2 * k] = re;
        o[2 * k + 1] = im;
    }
}

void clip(cfloat* out, int64_t n) {
    float* o = reinterpret_cast<float*>(out);
    for (int64_t k = 0; k < 2 * n; ++k) o[k] = o[k] > 1.0f ? 1.0f : (o[k] < -1.0f ? -1.0f : o[k]);
}

}  // namespace HW_AIR_LOOPS

#if defined(HW_AIR_WIDE)
const Kernels HW_AIR_TABLE = {true, 
    HW_AIR_LOOPS::mix, HW_AIR_LOOPS::rotate, HW_AIR_LOOPS::tone_add, HW_AIR_LOOPS::noise_add, HW_AIR_LOOPS::phase_walk,
    HW_AIR_LOOPS::flaws, HW_AIR_LOOPS::clip};
#else
const Kernels HW_AIR_TABLE = {false, 
    HW_AIR_LOOPS::mix, HW_AIR_LOOPS::rotate, HW_AIR_LOOPS::tone_add, HW_AIR_LOOPS::noise_add, HW_AIR_LOOPS::phase_walk,
    HW_AIR_LOOPS::flaws, HW_AIR_LOOPS::clip};
#endif

}  // namespace air
