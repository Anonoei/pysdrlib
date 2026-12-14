#pragma once

// pysdrlib's digital down-converter: real or complex samples at one rate -> complex samples at a lower rate, centred on any
// frequency of the input. The RX-888 runs its ADC's real samples through it (extio), and a device's receive stream can
// (hardware_rx.hpp).
//
//     hw::dsp::Ddc ddc(64e6, 2e6, true);   // real input at 64 MS/s, complex output at 2 MS/s
//     ddc.set_shift(7.1e6);                 // the input frequency that becomes 0 Hz
//     ddc.process(adc, count, out);         // appends to `out` what `count` input samples complete
//
// How: fast convolution (overlap-save) with the decimation done in the frequency domain, in one or two stages. A stage
// takes an N-point FFT of its input, keeps the M bins around the frequency being tuned to, weights them by a Kaiser-window
// lowpass, and takes an M-point inverse FFT: that is the band, filtered, at N/M times lower a rate. The bins are moved
// whole; what is left of the shift (under half a bin) is a mixer on the output. Tuning is exact, and the phase of what
// comes out is that of mixing the input sample by sample, whatever the shift, so a tone stays one tone across blocks.
//
// Its output: 80% of each output rate is passband (to +-0.4 of it), flat to within a few thousandths of a dB, with
// everything beyond +-0.5 of it 100 dB down (nothing from outside the band folds into it). Full scale in is full scale
// out: a complex tone of amplitude 1, or a real one of amplitude 1 (a full-scale ADC), comes out with amplitude 1.
// Rates: any. Where the output rate is the input's times p/q with p and q of no prime factors but 2, 3 and 5 (as FFT
// sizes must be), q up to 65536, the FFTs make it alone (2.4 or 2.048 MS/s of 64, 48 kS/s of 2.4 MS/s...).
// Otherwise they make such a rate a quarter or more above it, and a polyphase resampler the rest (44.1 kS/s...). Below 1/64 of the input rate a first stage
// decimates by a power of two, so the second's filter stays short.

#include "vec.hpp"
#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <memory>
#include <new>
#include <numeric>
#include <stdexcept>
#include <tuple>
#include <vector>

#include "pysdrlib/convert/cpu.hpp"
#include "pffft.h"
#include "pysdrlib/fft/fft.hpp"
#include "dsp/vec_avx2.hpp"

namespace hw {
namespace dsp {

using cfloat = std::complex<float>;

constexpr double PI = 3.14159265358979323846;
constexpr double PASS = 0.4;      // passband edge, as a fraction of the output rate (each side of 0 Hz)
constexpr double STOP = 0.5;      // stopband edge: the output's Nyquist frequency, so nothing aliases into it
constexpr double ATTEN_DB = 100.0;   // the stopband's depth (the default; `Ddc` takes another)
constexpr double MIN_PASS = 0.25, MAX_PASS = 0.46, MIN_ATTEN_DB = 40.0, MAX_ATTEN_DB = 140.0;
constexpr double MIN_RATIO = 1.0 / 64;    // below it, a first stage decimates by a power of two
constexpr int MAX_FFT = 1 << 22;
constexpr long MAX_DENOMINATOR = 1L << 16;   // (a stage's FFT is a multiple of it)

// Whether a stage's FFT may be `n` points: 2^a 3^b 5^c, a multiple of 32 for a real transform (PFFFT's rule) and of 16
// for a complex one
inline bool fft_size_ok(long n, bool real) {
    if (n <= 0 || n % (real ? 32 : 16)) return false;
    for (long f : {2L, 3L, 5L})
        while (n % f == 0) n /= f;
    return n == 1;
}

// The numbers up to `most` with no prime factors but 2, 3 and 5, ascending
inline std::vector<long> smooth_numbers(long most) {
    std::vector<long> out;
    for (long a = 1; a <= most; a *= 2)
        for (long b = a; b <= most; b *= 3)
            for (long c = b; c <= most; c *= 5) out.push_back(c);
    std::sort(out.begin(), out.end());
    return out;
}

// The ratio p/q nearest `ratio` (lowest terms, p and q smooth, so the FFT sizes in and out both are), preferring the
// smallest q among equals
inline std::pair<long, long> nearest_ratio(double ratio) {
    static const std::vector<long> smooth = smooth_numbers(MAX_DENOMINATOR);
    std::pair<long, long> best{0, 1};
    double error = INFINITY;
    for (long q : smooth) {
        const double want = ratio * double(q);
        auto above = std::lower_bound(smooth.begin(), smooth.end(), static_cast<long>(std::ceil(want)));
        for (auto it : {above, above == smooth.begin() ? above : above - 1}) {
            if (it == smooth.end()) continue;
            const long p = *it;
            const double e = std::abs(double(p) / double(q) - ratio);
            if (e < error * (1 - 1e-12)) {
                error = e;
                const long g = std::gcd(p, q);
                best = {p / g, q / g};
            }
        }
        if (error <= ratio * 1e-15) break;   // exact
    }
    if (best.first == 0) throw std::invalid_argument("the output rate is too low for the input rate");
    return best;
}

struct AlignedFree {
    void operator()(float* p) const { pffft_aligned_free(p); }
};
using Floats = std::unique_ptr<float[], AlignedFree>;
inline Floats aligned_floats(size_t n) {
    void* p = pffft_aligned_malloc(std::max<size_t>(n, 4) * sizeof(float));
    if (!p) throw std::bad_alloc();
    std::fill_n(static_cast<float*>(p), std::max<size_t>(n, 4), 0.0f);
    return Floats(static_cast<float*>(p));
}

struct SetupFree {
    void operator()(PFFFT_Setup* s) const { pffft_destroy_setup(s); }
};
using Setup = std::unique_ptr<PFFFT_Setup, SetupFree>;
inline Setup fft_setup(int n, bool real) {
    PFFFT_Setup* s = pffft_new_setup(n, real ? PFFFT_REAL : PFFFT_COMPLEX);
    if (!s) throw std::invalid_argument("no FFT of that size");
    return Setup(s);
}

// The complex transforms' kernel for this CPU (PYSDRLIB_SIMD caps it, as the conversion's)
inline const pysdrlib::fft::Kernels& fft_kernels() {
    return hw::simd_level() >= hw::Simd::avx2 ? pysdrlib::fft::kernels_avx2 : pysdrlib::fft::kernels_generic;
}

inline double bessel_i0(double x) {
    double sum = 1, term = 1;
    for (int k = 1; k < 500; k++) {
        const double t = x / (2.0 * k);
        term *= t * t;
        sum += term;
        if (term < 1e-17 * sum) break;
    }
    return sum;
}

// Taps of a Kaiser-window lowpass: `atten` dB down from `stop`, flat to `pass` (both as fractions of the sample rate)
inline std::vector<double> kaiser_lowpass(double pass, double stop, double atten) {
    const double width = stop - pass;
    const int taps = static_cast<int>(std::ceil((atten - 7.95) / (14.36 * width))) | 1;   // (odd: a whole-sample delay)
    const double beta = atten > 50 ? 0.1102 * (atten - 8.7) : 0.5842 * std::pow(atten - 21, 0.4) + 0.07886 * (atten - 21);
    const double cutoff = (pass + stop) / 2, centre = (taps - 1) / 2.0, i0 = bessel_i0(beta);
    std::vector<double> h(taps);
    double sum = 0;
    for (int n = 0; n < taps; n++) {
        const double t = n - centre, r = t / centre;
        const double sinc = t == 0 ? 2 * cutoff : std::sin(2 * PI * cutoff * t) / (PI * t);
        h[n] = sinc * bessel_i0(beta * std::sqrt(std::max(0.0, 1 - r * r))) / i0;
        sum += h[n];
    }
    for (auto& v : h) v /= sum;   // unity gain at 0 Hz
    return h;
}

// One overlap-save stage, decimating by n/m (see the top of the file)
class Stage {
public:
    // in_rate: its input's; p/q: output rate / input rate; pass, stop: the filter's edges [Hz]
    Stage(double in_rate, long p, long q, double pass, double stop, bool real, double gain, double atten = ATTEN_DB)
        : real_(real), in_rate_(in_rate) {
        const std::vector<double> h = kaiser_lowpass(pass / in_rate, stop / in_rate, atten);
        const long taps = static_cast<long>(h.size());
        // The smallest FFT that fits 4 filter lengths (so at least 3/4 of each block is new input), with whole numbers of
        // output samples for the block and for its new input
        const long least = std::max(4 * (taps - 1), 8192L);
        for (long n = (least + q - 1) / q * q;; n += q) {   // (multiples of q: whole output samples per block)
            if (n > MAX_FFT) throw std::invalid_argument("the output rate is too low for the input rate");
            if (!fft_size_ok(n, real)) continue;
            const long m = n / q * p;
            if (m < 32 || !fft_size_ok(m, false)) continue;
            const long step = (n - (taps - 1)) / q * q;   // new input per block: a multiple of q (whole outputs)
            if (step * 4 < n * 3) continue;
            n_ = static_cast<int>(n);
            m_ = static_cast<int>(m);
            step_ = static_cast<int>(step);
            break;
        }
        overlap_ = n_ - step_;
        keep_from_ = static_cast<int>(static_cast<long>(overlap_) * m_ / n_);
        delay_ = (taps - 1) / 2.0;

        // With AVX2, pysdrlib's FFT does the transforms (more than twice as fast as PFFFT there). Without, PFFFT does
        // (the same speed or better)
        const pysdrlib::fft::Kernels& kernels = fft_kernels();
        if (kernels.avx2) {
            kernels_ = &kernels;
            if (real_) rfwd_ = std::make_unique<pysdrlib::fft::RealPlan<float>>(n_);
            else fwd_ = std::make_unique<pysdrlib::fft::Plan<float>>(n_);
            inv_ = std::make_unique<pysdrlib::fft::Plan<float>>(m_);
        } else {
            pfwd_ = fft_setup(n_, real_);
            pinv_ = fft_setup(m_, false);
        }
        const int comps = real_ ? 1 : 2;
        buf_ = aligned_floats(size_t(n_) * comps);
        spec_ = aligned_floats(size_t(n_) * 2 + 2);
        bins_ = aligned_floats(size_t(m_) * 2);
        gather_ = aligned_floats(size_t(m_) * 2);
        work_ = aligned_floats(size_t(std::max(n_, m_)) * 4);

        // The filter's spectrum at the m bins kept (m/2 each side of 0), with the FFTs' scaling and the gain folded in
        Floats ht = aligned_floats(size_t(n_) * 2), hf = aligned_floats(size_t(n_) * 2);
        for (long t = 0; t < taps; t++) ht[2 * t] = static_cast<float>(h[t]);
        Setup c = fft_setup(n_, false);
        pffft_transform_ordered(c.get(), ht.get(), hf.get(), work_.get(), PFFFT_FORWARD);
        filter_.resize(size_t(m_) * 2);
        const float scale = static_cast<float>(gain / n_);
        for (int j = 0; j < m_; j++) {
            const int k = j < m_ / 2 ? j : n_ - (m_ - j);   // bin of the input's spectrum relative to the tuned one
            filter_[2 * j] = hf[2 * k] * scale;
            filter_[2 * j + 1] = hf[2 * k + 1] * scale;
        }
        rot_.resize(size_t(m_ - keep_from_) * 2);
        set_shift(0);
        reset();
    }

    double out_rate() const { return in_rate_ * m_ / n_; }
    int fft_size() const { return n_; }
    double delay() const { return delay_; }   // group delay, in input samples
    size_t pending() const { return fill_ - overlap_; }   // input samples waiting for a whole block

    // The input frequency [Hz] that comes out at 0 Hz
    void set_shift(double hz) {
        bin_ = std::lround(hz * n_ / in_rate_);
        const double rest = hz - double(bin_) * in_rate_ / n_;   // the mixer's part: under half a bin
        fine_step_ = -2 * PI * rest / out_rate();
        const int kept = m_ - keep_from_;
        for (int j = 0; j < kept; j++) {   // (from the angle each time: no error builds up along a block)
            rot_[2 * j] = static_cast<float>(std::cos(fine_step_ * j));
            rot_[2 * j + 1] = static_cast<float>(std::sin(fine_step_ * j));
        }
    }

    void reset() {
        std::fill_n(buf_.get(), size_t(n_) * (real_ ? 1 : 2), 0.0f);
        fill_ = overlap_;
        block_phase_ = 0;
        fine_angle_ = 0;
    }

    // `count` input samples (floats if real, else interleaved I/Q): what they complete is appended to `out`
    void push(const float* in, size_t count, std::vector<cfloat>& out) {
        const int comps = real_ ? 1 : 2;
        while (count) {
            const size_t take = std::min(count, size_t(n_ - fill_));
            std::copy_n(in, take * comps, buf_.get() + size_t(fill_) * comps);
            fill_ += static_cast<int>(take);
            in += take * comps;
            count -= take;
            if (fill_ == n_) block(out);
        }
    }

private:
    // `count` bins of the input's spectrum from bin `k` on (wrapping at n) into gather_ at `j`: a real input's has only the
    // first half, the rest mirrors it (conjugated). Whole runs are copied
    void fetch(int j, int count, long k) {
        const float* sp = spec_.get();
        float* g = gather_.get();
        while (count > 0) {
            int run;
            if (!real_) {
                run = static_cast<int>(std::min<long>(count, n_ - k));
                std::copy_n(sp + 2 * k, 2 * run, g + 2 * j);
            } else if (k == 0) {   // (DC and Nyquist are packed in the first two floats)
                run = 1;
                g[2 * j] = sp[0];
                g[2 * j + 1] = 0;
            } else if (2 * k == n_) {
                run = 1;
                g[2 * j] = sp[1];
                g[2 * j + 1] = 0;
            } else if (2 * k < n_) {
                run = static_cast<int>(std::min<long>(count, (n_ - 1) / 2 - k + 1));
                std::copy_n(sp + 2 * k, 2 * run, g + 2 * j);
            } else {
                run = static_cast<int>(std::min<long>(count, n_ - k));
                for (int i = 0; i < run; i++) {
                    g[2 * (j + i)] = sp[2 * (n_ - k - i)];
                    g[2 * (j + i) + 1] = -sp[2 * (n_ - k - i) + 1];
                }
            }
            j += run;
            count -= run;
            k += run;
            if (k >= n_) k -= n_;
        }
    }

    // A whole block in buf_: its new input's outputs, then the last `overlap_` samples move to the front. (The complex
    // arithmetic is written out: std::complex's operator* is a library call that checks for infinities)
    void block(std::vector<cfloat>& out) {
        if (fwd_) {
            pysdrlib::fft::transform(*kernels_, *fwd_, buf_.get(), false, 1.0f, work_.get(), spec_.get());
        } else if (rfwd_) {
            pysdrlib::fft::transform_real(*kernels_, *rfwd_, buf_.get(), 1.0f, work_.get(), spec_.get());
            spec_[1] = spec_[size_t(n_)];   // (PFFFT's layout, which fetch() reads: half the sample rate in 0 Hz's imaginary)
        } else pffft_transform_ordered(pfwd_.get(), buf_.get(), spec_.get(), work_.get(), PFFFT_FORWARD);
        float* b = bins_.get();
        const int half = m_ / 2;
        // The input's bins around the tuned one, bin 0 of the output (DC) first: from bin_ for half of them, and the half
        // before it after
        fetch(0, half, ((bin_ % n_) + n_) % n_);
        fetch(half, m_ - half, (((bin_ - (m_ - half)) % n_) + n_) % n_);
        if (kernels_) vec::avx2_cmul(b, gather_.get(), filter_.data(), size_t(m_));
        else vec::cmul(b, gather_.get(), filter_.data(), size_t(m_));
        if (inv_) pysdrlib::fft::transform(*kernels_, *inv_, b, true, 1.0f, work_.get(), b);
        else pffft_transform_ordered(pinv_.get(), b, b, work_.get(), PFFFT_BACKWARD);

        // The bins moved whole mixed the block as if it began at sample 0: turn it to where it is in the stream, and the
        // mixer turns each sample by what is left of the shift
        const double angle = -2 * PI * double(block_phase_) / n_ + fine_angle_;
        const float cr = static_cast<float>(std::cos(angle)), ci = static_cast<float>(std::sin(angle));
        const long long advance = ((static_cast<long long>(bin_) % n_ + n_) % n_) * step_ % n_;
        block_phase_ = (block_phase_ + advance) % n_;
        const int kept = m_ - keep_from_;
        fine_angle_ = std::remainder(fine_angle_ + fine_step_ * kept, 2 * PI);
        const size_t at = out.size();
        out.resize(at + size_t(kept));
        float* o = reinterpret_cast<float*>(out.data() + at);
        if (kernels_) {
            vec::avx2_cmul_turned(o, b + 2 * keep_from_, rot_.data(), cr, ci, size_t(kept));
        } else {
            vec::cmul(o, b + 2 * keep_from_, rot_.data(), size_t(kept));
            vec::cmul_const(o, o, cr, ci, size_t(kept));
        }

        const int comps = real_ ? 1 : 2;
        std::copy_n(buf_.get() + size_t(step_) * comps, size_t(overlap_) * comps, buf_.get());
        fill_ = overlap_;
    }

    bool real_;
    double in_rate_;
    int n_ = 0, m_ = 0, step_ = 0, overlap_ = 0, keep_from_ = 0, fill_ = 0;
    double delay_ = 0;
    Setup pfwd_, pinv_;   // PFFFT's, where pysdrlib's FFT (below) isn't used
    std::unique_ptr<pysdrlib::fft::Plan<float>> fwd_, inv_;
    std::unique_ptr<pysdrlib::fft::RealPlan<float>> rfwd_;
    const pysdrlib::fft::Kernels* kernels_ = nullptr;
    Floats buf_, spec_, bins_, work_, gather_;
    std::vector<float> filter_, rot_;   // (interleaved I/Q) the filter at the bins kept; the mixer's turn at each output
    long bin_ = 0;
    long long block_phase_ = 0;
    double fine_step_ = 0, fine_angle_ = 0;
};

// The smallest ratio p/q at least `least` (p and q smooth, q up to MAX_DENOMINATOR), as (p, q); (0, 1) if none is at most
// `most`
inline std::pair<long, long> ratio_at_least(double least, double most) {
    static const std::vector<long> smooth = smooth_numbers(MAX_DENOMINATOR);
    std::pair<long, long> best{0, 1};
    double value = INFINITY;
    for (long q : smooth) {
        auto it = std::lower_bound(smooth.begin(), smooth.end(), static_cast<long>(std::ceil(least * double(q))));
        if (it == smooth.end()) continue;
        const double v = double(*it) / double(q);
        if (v >= least && v <= most && v < value * (1 - 1e-12)) {
            value = v;
            const long g = std::gcd(*it, q);
            best = {*it / g, q / g};
        }
    }
    return best;
}

// A fractional resampler (complex samples): a Kaiser-windowed sinc at each output's instant, from a table of PHASES
// phases between which it interpolates linearly. Flat to `pass`, `atten` dB down from `stop` [Hz]: what is between
// folds into the band's edges only. Zero phase: output k is the input's at k * in/out, the first input sample's at 0
class Resampler {
public:
    static constexpr int PHASES = 512;

    Resampler(double in_rate, double out_rate, double pass, double stop, double atten = ATTEN_DB)
        : in_rate_(in_rate), out_rate_(out_rate), step_(in_rate / out_rate) {
        const double width = (stop - pass) / in_rate;
        taps_ = 4 * std::max(2, static_cast<int>(std::ceil((atten - 7.95) / (14.36 * width) / 4)));   // (a multiple of 4)
        const double cutoff = (pass + stop) / 2 / in_rate, beta = 0.1102 * (atten - 8.7), i0 = bessel_i0(beta);
        const double reach = taps_ / 2.0;
        table_.resize(size_t(PHASES + 1) * size_t(taps_) * 2);   // (each tap twice: for I and for Q)
        for (int i = 0; i <= PHASES; i++) {
            double sum = 0;
            float* row = &table_[size_t(i) * size_t(taps_) * 2];
            for (int j = 0; j < taps_; j++) {
                const double t = double(i) / PHASES + (reach - 1) - j;   // from input sample j of the window to the instant
                const double r = t / reach;
                const double sinc = t == 0 ? 2 * cutoff : std::sin(2 * PI * cutoff * t) / (PI * t);
                const double h = std::abs(r) >= 1 ? 0.0 : sinc * bessel_i0(beta * std::sqrt(1 - r * r)) / i0;
                row[2 * j] = static_cast<float>(h);
                sum += h;
            }
            for (int j = 0; j < taps_; j++) row[2 * j] = row[2 * j + 1] = static_cast<float>(row[2 * j] / sum);   // unity gain at 0 Hz
        }
        reset();
    }

    double pending() const { return double(buf_.size()) - at_; }   // input samples held, after the next instant

    void reset() {
        buf_.assign(size_t(taps_ / 2 - 1), cfloat(0.0f, 0.0f));
        at_ = taps_ / 2 - 1;   // the next output's instant, in samples of buf_ (the first input sample is at taps/2 - 1)
    }

    void push(const cfloat* in, size_t count, std::vector<cfloat>& out) {
        buf_.insert(buf_.end(), in, in + count);
        const float* x = reinterpret_cast<const float*>(buf_.data());
        const long have = static_cast<long>(buf_.size());
        out.reserve(out.size() + static_cast<size_t>(double(count) / step_) + 2);
        const long lead = taps_ / 2 - 1;
        for (;;) {
            const long n = static_cast<long>(at_);   // (at_ is never negative)
            const long first = n - lead;
            if (first + taps_ > have) break;
            const double pos = (at_ - double(n)) * PHASES;
            const int i = std::min(static_cast<int>(pos), PHASES - 1);
            const float mu = static_cast<float>(pos - i);
            const float* a = &table_[size_t(i) * size_t(taps_) * 2];
            float re, im;
            vec::interp_dot(a, a + 2 * taps_, mu, x + 2 * first, size_t(taps_) * 2, re, im);
            out.emplace_back(re, im);
            at_ += step_;
        }
        const long drop = std::max(0L, static_cast<long>(std::floor(at_)) - (taps_ / 2 - 1));   // what no output needs
        if (drop > 0) {
            buf_.erase(buf_.begin(), buf_.begin() + std::min<long>(drop, have));
            at_ -= double(drop);
        }
    }

private:
    double in_rate_, out_rate_, step_;
    int taps_ = 0;
    std::vector<float> table_;
    std::vector<cfloat> buf_;
    double at_ = 0;
};

class Ddc {
public:
    // in_rate, out_rate [S/s]; out_rate at most in_rate, or half of it for real input (all of a real input's band).
    // real: the input is real samples, not I/Q
    // pass: the passband's edge, as a fraction of the output rate either side of 0 Hz (0.25-0.46: 0.4 is 80% of it flat);
    // atten_db: how far down the stopband is (40-140): a shallower one and a wider passband are shorter filters
    Ddc(double in_rate, double out_rate, bool real, double pass = PASS, double atten_db = ATTEN_DB)
        : real_(real), in_rate_(in_rate), pass_(pass), atten_(atten_db) {
        if (!(in_rate > 0) || !(out_rate > 0)) throw std::invalid_argument("rates must be positive");
        if (!(pass >= MIN_PASS && pass <= MAX_PASS)) throw std::invalid_argument("the passband is 0.25 to 0.46 of the rate out");
        if (!(atten_db >= MIN_ATTEN_DB && atten_db <= MAX_ATTEN_DB)) throw std::invalid_argument("the stopband is 40 to 140 dB down");
        const double most = real ? 0.5 : 1.0;
        const double ratio = std::min(out_rate / in_rate, most);
        out_rate_ = in_rate * ratio;
        const double gain = real ? 2.0 : 1.0;
        auto [p, q] = nearest_ratio(ratio);
        if (std::abs(double(p) / double(q) - ratio) <= ratio * 1e-12) {   // the FFTs make it exactly
            out_rate_ = in_rate * double(p) / double(q);
            if (!real && p == q) return;   // no decimation: the mixer alone
            build(p, q, pass_ * out_rate_, gain);
        } else {
            // The FFTs to a rate they make, a quarter above it at least, and a resampler from there: with no FFT at all
            // where there is none (complex input wanted at above 80% of its rate)
            const double pass = pass_ * out_rate_, stop = std::min((1 - pass_) * out_rate_, 0.5 * in_rate * most);   // (what folds into the passband is the stopband)
            auto [mp, mq] = ratio_at_least(1.25 * ratio, most);
            if (mp == 0) {
                if (real) std::tie(mp, mq) = std::pair<long, long>{1, 2};
                else mp = mq = 1;
            }
            double mid = in_rate;
            if (mp != mq) {
                build(mp, mq, pass, gain);
                mid = stages_.back()->out_rate();
            }
            resampler_.reset(new Resampler(mid, out_rate_, pass, std::min(stop, 0.5 * mid), atten_));
        }
        set_shift(0);
    }

    double in_rate() const { return in_rate_; }
    double out_rate() const { return out_rate_; }
    bool real() const { return real_; }
    size_t stages() const { return stages_.size(); }
    int fft_size(size_t stage) const { return stages_.at(stage)->fft_size(); }
    bool resamples() const { return resampler_ != nullptr; }
    // Group delay [input samples]: an output sample is the input around this long before it (the filters are symmetric)
    double delay() const {
        double d = 0, scale = 1;
        for (const auto& s : stages_) {
            d += s->delay() * scale;
            scale = in_rate_ / s->out_rate();
        }
        return d;   // (the resampler's is none)
    }
    // Input samples taken but not yet in an output (they complete a block later)
    double pending() const {
        double d = 0, scale = 1;
        for (const auto& s : stages_) {
            d += double(s->pending()) * scale;
            scale = in_rate_ / s->out_rate();
        }
        if (resampler_) d += resampler_->pending() * scale;
        return d;
    }

    // The input frequency [Hz] that comes out at 0 Hz; may change while running (the next block takes it)
    void set_shift(double hz) {
        shift_ = hz;
        if (!stages_.empty()) {
            stages_.front()->set_shift(hz);
            return;
        }
        mix_step_ = -2 * PI * hz / in_rate_;
        mix_rot_.resize(2 * MIX_RUN);
        for (size_t i = 0; i < MIX_RUN; i++) {
            mix_rot_[2 * i] = static_cast<float>(std::cos(mix_step_ * double(i)));
            mix_rot_[2 * i + 1] = static_cast<float>(std::sin(mix_step_ * double(i)));
        }
    }
    double shift() const { return shift_; }

    // `count` input samples (floats if real, else interleaved I/Q, `count` complex ones): appends to `out` the output they
    // complete; returns how many
    size_t process(const float* in, size_t count, std::vector<cfloat>& out) {
        const size_t before = out.size();
        in_seen_ += count;
        std::vector<cfloat>& to = resampler_ ? mid_ : out;   // what the FFTs (or the mixer) make
        if (resampler_) mid_.clear();
        if (stages_.empty()) {
            mix(in, count, to);
        } else if (stages_.size() == 1) {
            stages_[0]->push(in, count, to);
        } else {
            between_.clear();
            stages_[0]->push(in, count, between_);
            stages_[1]->push(reinterpret_cast<const float*>(between_.data()), between_.size(), to);
        }
        if (resampler_) resampler_->push(mid_.data(), mid_.size(), out);
        out_made_ += out.size() - before;
        return out.size() - before;
    }

    // `count` input samples were lost: what is pending is dropped and the stages start again. Returns how many output
    // samples go missing with them (those the lost input, and what was pending, would have made), so the output's count
    // keeps time with the input's
    uint64_t skip(uint64_t count) {
        in_seen_ += count;
        const uint64_t target = static_cast<uint64_t>(static_cast<long double>(in_seen_) * out_rate_ / in_rate_);
        const uint64_t lost = target > out_made_ ? target - out_made_ : 0;
        out_made_ += lost;
        for (auto& s : stages_) s->reset();
        if (resampler_) resampler_->reset();
        return lost;
    }

    // Back to the start (nothing taken, nothing made): before a stream begins again
    void reset() {
        for (auto& s : stages_) s->reset();
        if (resampler_) resampler_->reset();
        in_seen_ = out_made_ = 0;
        mix_angle_ = 0;
    }

private:
    // The FFT stages to in_rate * p / q, flat to `pass` [Hz]: two where p/q is below MIN_RATIO, the first decimating by a
    // power of two that leaves the second at [1/64, 1/32)
    void build(long p, long q, double pass, double gain) {
        const double to = in_rate_ * double(p) / double(q);
        long first = 1;
        while (double(p) / double(q) * double(first) < MIN_RATIO) first *= 2;
        if (first > 1) {
            const double between = in_rate_ / double(first);
            stages_.emplace_back(new Stage(in_rate_, 1, first, STOP * to, STOP * between, real_, gain, atten_));
            const long g = std::gcd(p * first, q);
            stages_.emplace_back(new Stage(between, p * first / g, q / g, pass, STOP * to, false, 1.0, atten_));
        } else {
            stages_.emplace_back(new Stage(in_rate_, p, q, pass, STOP * to, real_, gain, atten_));
        }
    }

    // No FFT stage: mix the input alone (complex)
    void mix(const float* in, size_t count, std::vector<cfloat>& out) {
        const size_t before = out.size();
        out.resize(before + count);
        float* o = reinterpret_cast<float*>(out.data() + before);
        if (mix_step_ == 0) {
            std::copy_n(in, 2 * count, o);
            return;
        }
        // A turn for each sample of a run of MIX_RUN from a table, times the run's start (from the angle, kept in double):
        // no error builds up
        for (size_t from = 0; from < count; from += MIX_RUN) {
            const size_t n = std::min(MIX_RUN, count - from);
            const float cr = static_cast<float>(std::cos(mix_angle_)), ci = static_cast<float>(std::sin(mix_angle_));
            float* dst = o + 2 * from;
            vec::cmul(dst, in + 2 * from, mix_rot_.data(), n);
            vec::cmul_const(dst, dst, cr, ci, n);
            mix_angle_ = std::remainder(mix_angle_ + mix_step_ * double(n), 2 * PI);
        }
    }

    bool real_;
    double in_rate_, out_rate_ = 0;
    double pass_ = PASS, atten_ = ATTEN_DB;
    double shift_ = 0;
    std::vector<std::unique_ptr<Stage>> stages_;
    std::unique_ptr<Resampler> resampler_;
    std::vector<cfloat> between_, mid_;
    static constexpr size_t MIX_RUN = 1024;
    double mix_angle_ = 0, mix_step_ = 0;
    std::vector<float> mix_rot_;
    uint64_t in_seen_ = 0, out_made_ = 0;
};

}  // namespace dsp
}  // namespace hw
