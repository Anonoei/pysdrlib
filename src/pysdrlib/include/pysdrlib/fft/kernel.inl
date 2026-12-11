// The FFT's kernel, built twice by whoever uses it: for any CPU of the platform and with AVX2 (see fft.hpp). Define
// PYSDRLIB_FFT_BUILD (this build's namespace) and PYSDRLIB_FFT_TABLE (kernels_generic or kernels_avx2) before including
// it. One source for GCC, Clang and MSVC (which has no way to build a single function for another instruction set).
//
// Only plain loops over raw pointers, intrinsics and functions of this build's own (in an anonymous namespace): an inline
// function of a library header compiled here with AVX2 could be the copy the linker keeps for everyone, and run on a CPU
// without it. No multiply is fused with an add (build with -ffp-contract=off), so every build gives the same bits.
//
// One transform of n = 8 M points in eight lanes (four-step): lane l holds x[8 i + l], which is x as it lies in memory.
// (1) an M-point transform of every lane at once: Stockham (no bit reversal), radix 3, 5 and 4, the first pass reading x
// itself, the last one (radix 8, 4 or 2, or the last odd one) with no twiddles. (2) eight bins k at a time, turned into
// columns, times exp(-2 pi j l k/n), then an 8-point transform across the lanes, whose results lie contiguous: X[k + M r].
// Inverse (unscaled, as forward is): re and im swapped going in and coming out. An element of the transform is eight lanes
// of re and of im (C8), 16 numbers in work: a cache line of floats, two of doubles.
#include "pysdrlib/fft/table.hpp"

#if defined(__AVX2__) || defined(_M_X64)
#include <immintrin.h>
#endif

#if !defined(PYSDRLIB_FFT_BUILD) || !defined(PYSDRLIB_FFT_TABLE)
#error "define PYSDRLIB_FFT_BUILD and PYSDRLIB_FFT_TABLE (see fft.hpp)"
#endif

#if defined(_MSC_VER)
#define PD_INLINE __forceinline
#else
#define PD_INLINE inline __attribute__((always_inline))
#endif

namespace pysdrlib {
namespace fft {
namespace PYSDRLIB_FFT_BUILD {
namespace {

// Eight floats: AVX2, else two of the compiler's four-float vectors (SSE2, NEON), else (MSVC) two of SSE2's, else an array
#if defined(__AVX2__)
typedef __m256 v8f;
PD_INLINE v8f ld(const float *p) { return _mm256_loadu_ps(p); }
PD_INLINE void store8(float *p, v8f a) { _mm256_storeu_ps(p, a); }
PD_INLINE v8f add8(v8f a, v8f b) { return _mm256_add_ps(a, b); }
PD_INLINE v8f sub8(v8f a, v8f b) { return _mm256_sub_ps(a, b); }
PD_INLINE v8f mul8(v8f a, v8f b) { return _mm256_mul_ps(a, b); }
PD_INLINE v8f all8(float a) { return _mm256_set1_ps(a); }
#elif defined(__GNUC__)
// Two of four, not one of eight: GCC warns that a 32-byte one would be passed differently by code built with AVX
typedef float v4f __attribute__((vector_size(16), may_alias));
struct v8f { v4f a, b; };
PD_INLINE v8f ld(const float *p) { v8f v; __builtin_memcpy(&v.a, p, sizeof v.a); __builtin_memcpy(&v.b, p + 4, sizeof v.b); return v; }
PD_INLINE void store8(float *p, v8f v) { __builtin_memcpy(p, &v.a, sizeof v.a); __builtin_memcpy(p + 4, &v.b, sizeof v.b); }
PD_INLINE v8f add8(v8f x, v8f y) { return {x.a + y.a, x.b + y.b}; }
PD_INLINE v8f sub8(v8f x, v8f y) { return {x.a - y.a, x.b - y.b}; }
PD_INLINE v8f mul8(v8f x, v8f y) { return {x.a * y.a, x.b * y.b}; }
PD_INLINE v8f all8(float x) { const v4f v = {x, x, x, x}; return {v, v}; }
#elif defined(_M_X64)
struct v8f { __m128 a, b; };
PD_INLINE v8f ld(const float *p) { return {_mm_loadu_ps(p), _mm_loadu_ps(p + 4)}; }
PD_INLINE void store8(float *p, v8f v) { _mm_storeu_ps(p, v.a); _mm_storeu_ps(p + 4, v.b); }
PD_INLINE v8f add8(v8f x, v8f y) { return {_mm_add_ps(x.a, y.a), _mm_add_ps(x.b, y.b)}; }
PD_INLINE v8f sub8(v8f x, v8f y) { return {_mm_sub_ps(x.a, y.a), _mm_sub_ps(x.b, y.b)}; }
PD_INLINE v8f mul8(v8f x, v8f y) { return {_mm_mul_ps(x.a, y.a), _mm_mul_ps(x.b, y.b)}; }
PD_INLINE v8f all8(float x) { return {_mm_set1_ps(x), _mm_set1_ps(x)}; }
#else
struct v8f { float v[8]; };
PD_INLINE v8f ld(const float *p) { v8f r; for (int i = 0; i < 8; i++) r.v[i] = p[i]; return r; }
PD_INLINE void store8(float *p, v8f a) { for (int i = 0; i < 8; i++) p[i] = a.v[i]; }
PD_INLINE v8f add8(v8f a, v8f b) { for (int i = 0; i < 8; i++) a.v[i] += b.v[i]; return a; }
PD_INLINE v8f sub8(v8f a, v8f b) { for (int i = 0; i < 8; i++) a.v[i] -= b.v[i]; return a; }
PD_INLINE v8f mul8(v8f a, v8f b) { for (int i = 0; i < 8; i++) a.v[i] *= b.v[i]; return a; }
PD_INLINE v8f all8(float a) { v8f r; for (int i = 0; i < 8; i++) r.v[i] = a; return r; }
#endif

// Eight doubles, as two of four (AVX2), else an array
#ifdef __AVX2__
struct v8d { __m256d a, b; };
PD_INLINE v8d ld(const double *p) { return {_mm256_loadu_pd(p), _mm256_loadu_pd(p + 4)}; }
PD_INLINE void store8(double *p, v8d v) { _mm256_storeu_pd(p, v.a); _mm256_storeu_pd(p + 4, v.b); }
PD_INLINE v8d add8(v8d x, v8d y) { return {_mm256_add_pd(x.a, y.a), _mm256_add_pd(x.b, y.b)}; }
PD_INLINE v8d sub8(v8d x, v8d y) { return {_mm256_sub_pd(x.a, y.a), _mm256_sub_pd(x.b, y.b)}; }
PD_INLINE v8d mul8(v8d x, v8d y) { return {_mm256_mul_pd(x.a, y.a), _mm256_mul_pd(x.b, y.b)}; }
PD_INLINE v8d all8(double x) { return {_mm256_set1_pd(x), _mm256_set1_pd(x)}; }
#else
struct v8d { double v[8]; };
PD_INLINE v8d ld(const double *p) { v8d r; for (int i = 0; i < 8; i++) r.v[i] = p[i]; return r; }
PD_INLINE void store8(double *p, v8d a) { for (int i = 0; i < 8; i++) p[i] = a.v[i]; }
PD_INLINE v8d add8(v8d a, v8d b) { for (int i = 0; i < 8; i++) a.v[i] += b.v[i]; return a; }
PD_INLINE v8d sub8(v8d a, v8d b) { for (int i = 0; i < 8; i++) a.v[i] -= b.v[i]; return a; }
PD_INLINE v8d mul8(v8d a, v8d b) { for (int i = 0; i < 8; i++) a.v[i] *= b.v[i]; return a; }
PD_INLINE v8d all8(double x) { v8d r; for (int i = 0; i < 8; i++) r.v[i] = x; return r; }
#endif
template <class T> struct Wide;
template <> struct Wide<float> { typedef v8f type; };
template <> struct Wide<double> { typedef v8d type; };

template <class T> struct C8 { typename Wide<T>::type r, i; };
template <class T> PD_INLINE C8<T> operator+(C8<T> a, C8<T> b) { return {add8(a.r, b.r), add8(a.i, b.i)}; }
template <class T> PD_INLINE C8<T> operator-(C8<T> a, C8<T> b) { return {sub8(a.r, b.r), sub8(a.i, b.i)}; }
template <class T> PD_INLINE C8<T> turn(C8<T> a, typename Wide<T>::type wr, typename Wide<T>::type wi) { return {sub8(mul8(a.r, wr), mul8(a.i, wi)), add8(mul8(a.r, wi), mul8(a.i, wr))}; }
template <class T> PD_INLINE C8<T> load_c(const T *p) { return {ld(p), ld(p + 8)}; }
template <class T> PD_INLINE void store_c(T *p, C8<T> a) { store8(p, a.r); store8(p + 8, a.i); }

// x[0 .. 15] (eight complex) to lanes of re and of im (swap: the other way round), and back
PD_INLINE C8<float> split(const float *x, bool swap) {
    v8f re, im;
#ifdef __AVX2__
    const __m256 a = _mm256_loadu_ps(x), b = _mm256_loadu_ps(x + 8);
    const __m256 lo = _mm256_permute2f128_ps(a, b, 0x20), hi = _mm256_permute2f128_ps(a, b, 0x31);
    re = _mm256_shuffle_ps(lo, hi, 0x88);
    im = _mm256_shuffle_ps(lo, hi, 0xDD);
#else
    float r[8], i[8];
    for (int l = 0; l < 8; l++) { r[l] = x[2*l]; i[l] = x[2*l + 1]; }
    re = ld(r); im = ld(i);
#endif
    return swap ? C8<float>{im, re} : C8<float>{re, im};
}
PD_INLINE void join_up(v8f re, v8f im, float *x) {
#ifdef __AVX2__
    const __m256 lo = _mm256_unpacklo_ps(re, im), hi = _mm256_unpackhi_ps(re, im);
    _mm256_storeu_ps(x, _mm256_permute2f128_ps(lo, hi, 0x20));
    _mm256_storeu_ps(x + 8, _mm256_permute2f128_ps(lo, hi, 0x31));
#else
    float r[8], i[8];
    store8(r, re); store8(i, im);
    for (int l = 0; l < 8; l++) { x[2*l] = r[l]; x[2*l + 1] = i[l]; }
#endif
}

// lane j of r[l] becomes lane l of r[j]
PD_INLINE void transpose(v8f *r) {
#ifdef __AVX2__
    __m256 t[8], u[8];
    for (int i = 0; i < 4; i++) { t[2*i] = _mm256_unpacklo_ps(r[2*i], r[2*i + 1]); t[2*i + 1] = _mm256_unpackhi_ps(r[2*i], r[2*i + 1]); }
    for (int i = 0; i < 2; i++) {
        u[4*i] = _mm256_shuffle_ps(t[4*i], t[4*i + 2], 0x44); u[4*i + 1] = _mm256_shuffle_ps(t[4*i], t[4*i + 2], 0xEE);
        u[4*i + 2] = _mm256_shuffle_ps(t[4*i + 1], t[4*i + 3], 0x44); u[4*i + 3] = _mm256_shuffle_ps(t[4*i + 1], t[4*i + 3], 0xEE);
    }
    for (int i = 0; i < 4; i++) { r[i] = _mm256_permute2f128_ps(u[i], u[i + 4], 0x20); r[i + 4] = _mm256_permute2f128_ps(u[i], u[i + 4], 0x31); }
#else
    float in[8][8], out[8][8];
    for (int i = 0; i < 8; i++) store8(in[i], r[i]);
    for (int l = 0; l < 8; l++)
        for (int j = 0; j < 8; j++) out[l][j] = in[j][l];
    for (int i = 0; i < 8; i++) r[i] = ld(out[i]);
#endif
}

PD_INLINE C8<double> split(const double *x, bool swap) {
    v8d re, im;
#ifdef __AVX2__
    for (int h = 0; h < 2; h++) {
        const __m256d a = _mm256_loadu_pd(x + 8*h), b = _mm256_loadu_pd(x + 8*h + 4);
        const __m256d lo = _mm256_permute2f128_pd(a, b, 0x20), hi = _mm256_permute2f128_pd(a, b, 0x31);
        (h ? re.b : re.a) = _mm256_unpacklo_pd(lo, hi);
        (h ? im.b : im.a) = _mm256_unpackhi_pd(lo, hi);
    }
#else
    for (int l = 0; l < 8; l++) { re.v[l] = x[2*l]; im.v[l] = x[2*l + 1]; }
#endif
    return swap ? C8<double>{im, re} : C8<double>{re, im};
}
PD_INLINE void join_up(v8d re, v8d im, double *x) {
#ifdef __AVX2__
    for (int h = 0; h < 2; h++) {
        const __m256d r = h ? re.b : re.a, i = h ? im.b : im.a;
        const __m256d lo = _mm256_unpacklo_pd(r, i), hi = _mm256_unpackhi_pd(r, i);
        _mm256_storeu_pd(x + 8*h, _mm256_permute2f128_pd(lo, hi, 0x20));
        _mm256_storeu_pd(x + 8*h + 4, _mm256_permute2f128_pd(lo, hi, 0x31));
    }
#else
    for (int l = 0; l < 8; l++) { x[2*l] = re.v[l]; x[2*l + 1] = im.v[l]; }
#endif
}
PD_INLINE void transpose(v8d *r) {
#ifdef __AVX2__
    __m256d q[2][2][4]; // [rows half][columns half]: four by four, each turned over
    for (int h = 0; h < 2; h++)
        for (int w = 0; w < 2; w++) {
            __m256d m[4];
            for (int i = 0; i < 4; i++) m[i] = w ? r[4*h + i].b : r[4*h + i].a;
            const __m256d t0 = _mm256_unpacklo_pd(m[0], m[1]), t1 = _mm256_unpackhi_pd(m[0], m[1]);
            const __m256d t2 = _mm256_unpacklo_pd(m[2], m[3]), t3 = _mm256_unpackhi_pd(m[2], m[3]);
            q[h][w][0] = _mm256_permute2f128_pd(t0, t2, 0x20); q[h][w][1] = _mm256_permute2f128_pd(t1, t3, 0x20);
            q[h][w][2] = _mm256_permute2f128_pd(t0, t2, 0x31); q[h][w][3] = _mm256_permute2f128_pd(t1, t3, 0x31);
        }
    for (int h = 0; h < 2; h++)
        for (int i = 0; i < 4; i++) { r[4*h + i].a = q[0][h][i]; r[4*h + i].b = q[1][h][i]; }
#else
    v8d out[8];
    for (int l = 0; l < 8; l++)
        for (int j = 0; j < 8; j++) out[l].v[j] = r[j].v[l];
    for (int i = 0; i < 8; i++) r[i] = out[i];
#endif
}

template <class T> PD_INLINE void dft4(C8<T> a, C8<T> b, C8<T> c, C8<T> d, C8<T> &y0, C8<T> &y1, C8<T> &y2, C8<T> &y3) {
    const C8<T> apc = a + c, amc = a - c, bpd = b + d, bmd = b - d;
    y0 = apc + bpd; y2 = apc - bpd;
    y1 = {add8(amc.r, bmd.i), sub8(amc.i, bmd.r)};
    y3 = {sub8(amc.r, bmd.i), add8(amc.i, bmd.r)};
}
template <class T> PD_INLINE void dft8(const C8<T> *z, C8<T> *o) { // o[r] = sum_l z[l] exp(-2 pi j l r/8)
    typedef typename Wide<T>::type V;
    C8<T> e0, e1, e2, e3, f0, f1, f2, f3;
    dft4(z[0], z[2], z[4], z[6], e0, e1, e2, e3);
    dft4(z[1], z[3], z[5], z[7], f0, f1, f2, f3);
    const V h = all8(static_cast<T>(0.7071067811865476)), mh = all8(static_cast<T>(-0.7071067811865476));
    const C8<T> g1 = {mul8(h, add8(f1.r, f1.i)), mul8(h, sub8(f1.i, f1.r))};
    const C8<T> g3 = {mul8(h, sub8(f3.i, f3.r)), mul8(mh, add8(f3.r, f3.i))};
    o[0] = e0 + f0; o[4] = e0 - f0;
    o[1] = e1 + g1; o[5] = e1 - g1;
    o[2] = {add8(e2.r, f2.i), sub8(e2.i, f2.r)};
    o[6] = {sub8(e2.r, f2.i), add8(e2.i, f2.r)};
    o[3] = e3 + g3; o[7] = e3 - g3;
}

// The eight lanes of v the other way round
PD_INLINE v8f reversed(v8f v) {
#if defined(__AVX2__)
    const __m256 swapped = _mm256_permute2f128_ps(v, v, 1);
    return _mm256_permute_ps(swapped, 0x1B);
#else
    float in[8], out[8];
    store8(in, v);
    for (int i = 0; i < 8; i++) out[i] = in[7 - i];
    return ld(out);
#endif
}
PD_INLINE v8d reversed(v8d v) {
#ifdef __AVX2__
    return {_mm256_permute4x64_pd(v.b, 0x1B), _mm256_permute4x64_pd(v.a, 0x1B)};
#else
    v8d out;
    for (int i = 0; i < 8; i++) out.v[i] = v.v[7 - i];
    return out;
#endif
}

template <class T> PD_INLINE C8<T> scaled(C8<T> a, typename Wide<T>::type k) { return {mul8(a.r, k), mul8(a.i, k)}; }
// a - j b and a + j b
template <class T> PD_INLINE C8<T> minus_j(C8<T> a, C8<T> b) { return {add8(a.r, b.i), sub8(a.i, b.r)}; }
template <class T> PD_INLINE C8<T> plus_j(C8<T> a, C8<T> b) { return {sub8(a.r, b.i), add8(a.i, b.r)}; }

// The butterflies: o[k] = sum_l z[l] exp(-2 pi j l k/R)
template <int R> struct Dft;
template <> struct Dft<2> {
    template <class T> PD_INLINE static void run(const C8<T> *z, C8<T> *o) { o[0] = z[0] + z[1]; o[1] = z[0] - z[1]; }
};
template <> struct Dft<3> {
    template <class T> PD_INLINE static void run(const C8<T> *z, C8<T> *o) {
        const C8<T> t = z[1] + z[2], u = z[0] - scaled(t, all8(static_cast<T>(0.5)));
        const C8<T> v = scaled(z[1] - z[2], all8(static_cast<T>(0.8660254037844386)));
        o[0] = z[0] + t;
        o[1] = minus_j(u, v);
        o[2] = plus_j(u, v);
    }
};
template <> struct Dft<4> {
    template <class T> PD_INLINE static void run(const C8<T> *z, C8<T> *o) { dft4(z[0], z[1], z[2], z[3], o[0], o[1], o[2], o[3]); }
};
template <> struct Dft<5> {
    template <class T> PD_INLINE static void run(const C8<T> *z, C8<T> *o) {
        typedef typename Wide<T>::type V;
        const V c1 = all8(static_cast<T>(0.30901699437494745)), c2 = all8(static_cast<T>(-0.8090169943749475));
        const V s1 = all8(static_cast<T>(0.9510565162951535)), s2 = all8(static_cast<T>(0.5877852522924731));
        const C8<T> t1 = z[1] + z[4], t2 = z[2] + z[3], t3 = z[1] - z[4], t4 = z[2] - z[3];
        const C8<T> m1 = z[0] + scaled(t1, c1) + scaled(t2, c2), m2 = z[0] + scaled(t1, c2) + scaled(t2, c1);
        const C8<T> v1 = scaled(t3, s1) + scaled(t4, s2), v2 = scaled(t3, s2) - scaled(t4, s1);
        o[0] = z[0] + t1 + t2;
        o[1] = minus_j(m1, v1);
        o[4] = plus_j(m1, v1);
        o[2] = minus_j(m2, v2);
        o[3] = plus_j(m2, v2);
    }
};
template <> struct Dft<8> {
    template <class T> PD_INLINE static void run(const C8<T> *z, C8<T> *o) { dft8<T>(z, o); }
};

// Where a pass reads its element e: the input itself (the first pass), or the buffer the pass before wrote
template <class T> struct FromInput {
    const T *x;
    bool inverse;
    PD_INLINE C8<T> operator()(long long e) const { return split(x + 16*e, inverse); }
};
template <class T> struct FromWork {
    const T *a;
    PD_INLINE C8<T> operator()(long long e) const { return load_c(a + 16*e); }
};

// One Stockham pass: `s` interleaved transforms of m points, split into R of m/R each
template <int R, bool Turned, class T, class Load>
void pass(const Load load, T *out, long long m, long long s, const T *tw) {
    typedef typename Wide<T>::type V;
    const long long q = m/R;
    for (long long p = 0; p < q; p++) {
        V wr[R - 1], wi[R - 1];
        if (Turned)
            for (int k = 0; k < R - 1; k++) { wr[k] = all8(tw[2*k]); wi[k] = all8(tw[2*k + 1]); }
        tw += Turned ? 2*(R - 1) : 0;
        T *o = out + 16*s*R*p;
        for (long long j = 0; j < s; j++) {
            C8<T> z[R], y[R];
            for (int l = 0; l < R; l++) z[l] = load(j + s*(p + q*l));
            Dft<R>::run(z, y);
            store_c(o + 16*j, y[0]);
            for (int k = 1; k < R; k++) store_c(o + 16*(j + s*k), Turned ? turn(y[k], wr[k - 1], wi[k - 1]) : y[k]);
        }
    }
}

template <class T, class Load>
void any_pass(int radix, bool turned, const Load load, T *out, long long m, long long s, const T *tw) {
    switch (radix) {
    case 2: turned ? pass<2, true>(load, out, m, s, tw) : pass<2, false>(load, out, m, s, tw); break;
    case 3: turned ? pass<3, true>(load, out, m, s, tw) : pass<3, false>(load, out, m, s, tw); break;
    case 4: turned ? pass<4, true>(load, out, m, s, tw) : pass<4, false>(load, out, m, s, tw); break;
    case 5: turned ? pass<5, true>(load, out, m, s, tw) : pass<5, false>(load, out, m, s, tw); break;
    default: pass<8, false>(load, out, m, s, tw); break;   // (8 is only ever the last pass)
    }
}

template <class T>
void transform(const View<T> &plan, const T *x, bool inverse, T gain, T *work, T *out) {
    typedef typename Wide<T>::type V;
    const long long M = plan.n/8;
    T *a = work, *b = work + 16*M;   // a pass reads a and writes b
    const T *tw = plan.tw;
    long long m = M, s = 1;
    if (plan.passes == 0) store_c(b, split(x, inverse));   // (n = 8)
    for (int i = 0; i < plan.passes; i++) {
        const int radix = plan.radix[i];
        const bool turned = i + 1 < plan.passes;
        if (i == 0) any_pass(radix, turned, FromInput<T>{x, inverse}, b, m, s, tw);
        else any_pass(radix, turned, FromWork<T>{a}, b, m, s, tw);
        if (turned) {
            tw += 2*(radix - 1)*(m/radix);
            T *t = a; a = b; b = t;
        }
        m /= radix;
        s *= radix;
    }
    // x is all read by now: out may be x. The lanes' bins k .. k + 7 (fewer at the end, when 8 doesn't divide M)
    const V k8 = all8(gain);
    const T *join = plan.join;
    const T zeros[16] = {};
    for (long long k = 0; k < M; k += 8) {
        const long long count = M - k < 8 ? M - k : 8;
        V re[8], im[8];
        for (int v = 0; v < 8; v++) {
            const T *e = v < count ? b + 16*(k + v) : zeros;
            re[v] = ld(e); im[v] = ld(e + 8);
        }
        transpose(re);
        transpose(im);
        C8<T> z[8], o[8];
        z[0] = {re[0], im[0]};
        for (int l = 1; l < 8; l++, join += 16) z[l] = turn(C8<T>{re[l], im[l]}, ld(join), ld(join + 8));
        dft8<T>(z, o);
        for (int r = 0; r < 8; r++) {
            const V yr = mul8(o[r].r, k8), yi = mul8(o[r].i, k8);
            T *to = out + 2*(k + M*r);
            if (count == 8) {
                join_up(inverse ? yi : yr, inverse ? yr : yi, to);
            } else {
                T last[16];
                join_up(inverse ? yi : yr, inverse ? yr : yi, last);
                for (long long j = 0; j < 2*count; j++) to[j] = last[j];
            }
        }
    }
}

// n real samples: the transform Z of the n/2 complex numbers x holds, then each bin from it and its mirror image,
//   X[k] = (Z[k] + Z*[n/2-k])/2 - j W^k (Z[k] - Z*[n/2-k])/2,  W = exp(-2 pi j/n)
template <class T>
void transform_real(const RealView<T> &plan, const T *x, T gain, T *work, T *out) {
    typedef typename Wide<T>::type V;
    const long long M = plan.half.n;
    T *z = work + 4*M;   // (the complex transform's own work is the first 4 M)
    transform<T>(plan.half, x, false, gain, work, z);
    const T half = static_cast<T>(0.5);
    const V h = all8(half);
    const T *turns = plan.turns;
    long long k = 1;
    for (; k + 8 <= M; k += 8, turns += 16) {
        const C8<T> a = split(z + 2*k, false);
        C8<T> b = split(z + 2*(M - k - 7), false);
        b = {reversed(b.r), reversed(b.i)};
        const V er = mul8(h, add8(a.r, b.r)), ei = mul8(h, sub8(a.i, b.i));
        const C8<T> d = {mul8(h, sub8(a.r, b.r)), mul8(h, add8(a.i, b.i))};
        const C8<T> t = turn(d, ld(turns), ld(turns + 8));
        join_up(add8(er, t.i), sub8(ei, t.r), out + 2*k);
    }
    for (int v = 0; k < M; k++, v++) {   // (fewer than eight left)
        const T ar = z[2*k], ai = z[2*k + 1], br = z[2*(M - k)], bi = z[2*(M - k) + 1];
        const T er = half*(ar + br), ei = half*(ai - bi), dr = half*(ar - br), di = half*(ai + bi);
        const T wr = turns[v], wi = turns[8 + v];
        out[2*k] = er + (wr*di + wi*dr);
        out[2*k + 1] = ei - (wr*dr - wi*di);
    }
    const T dc = z[0], odd = z[1];
    out[0] = dc + odd;
    out[1] = 0;
    out[2*M] = dc - odd;
    out[2*M + 1] = 0;
}

void real_single(const RealView<float> &plan, const float *x, float gain, float *work, float *out) {
    transform_real<float>(plan, x, gain, work, out);
}
void real_wide(const RealView<double> &plan, const double *x, double gain, double *work, double *out) {
    transform_real<double>(plan, x, gain, work, out);
}

void single(const View<float> &plan, const float *x, bool inverse, float gain, float *work, float *out) {
    transform<float>(plan, x, inverse, gain, work, out);
}
void wide(const View<double> &plan, const double *x, bool inverse, double gain, double *work, double *out) {
    transform<double>(plan, x, inverse, gain, work, out);
}

}  // namespace
}  // namespace PYSDRLIB_FFT_BUILD

#if defined(__AVX2__)
extern const Kernels PYSDRLIB_FFT_TABLE = {true, PYSDRLIB_FFT_BUILD::single, PYSDRLIB_FFT_BUILD::wide,
                                          PYSDRLIB_FFT_BUILD::real_single, PYSDRLIB_FFT_BUILD::real_wide};
#else
extern const Kernels PYSDRLIB_FFT_TABLE = {false, PYSDRLIB_FFT_BUILD::single, PYSDRLIB_FFT_BUILD::wide,
                                          PYSDRLIB_FFT_BUILD::real_single, PYSDRLIB_FFT_BUILD::real_wide};
#endif

}  // namespace fft
}  // namespace pysdrlib

#undef PD_INLINE
