// pysdrlib.fft's loops: the FFT (include/pysdrlib/fft) over many rows at once, with the plans kept between calls, the
// rows spread over a few threads, and the framed power spectrum a spectrum analyzer asks for, read straight from one
// block of samples. No Python here: samples_pybind.cpp binds it (and releases the GIL around these).
#pragma once

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstring>
#include <exception>
#include <map>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#include "dsp/ddc.hpp"   // fft_kernels()
#include "pysdrlib/fft/fft.hpp"

namespace hw {
namespace dsp {
namespace fftbatch {

// The plans made so far, each a length once (a plan costs sines and cosines: more than a small transform does)
template <class P> class PlanCache {
public:
    std::shared_ptr<const P> get(long long n) {
        std::lock_guard<std::mutex> lock(mutex_);
        auto it = plans_.find(n);
        if (it != plans_.end()) return it->second;
        if (plans_.size() >= MAX_PLANS) plans_.clear();   // (callers keep theirs: a shared_ptr)
        return plans_.emplace(n, std::make_shared<const P>(n)).first->second;
    }

private:
    static constexpr size_t MAX_PLANS = 64;
    std::mutex mutex_;
    std::map<long long, std::shared_ptr<const P>> plans_;
};

template <class T> std::shared_ptr<const pysdrlib::fft::Plan<T>> complex_plan(long long n) {
    static PlanCache<pysdrlib::fft::Plan<T>> cache;
    return cache.get(n);
}
template <class T> std::shared_ptr<const pysdrlib::fft::RealPlan<T>> real_plan(long long n) {
    static PlanCache<pysdrlib::fft::RealPlan<T>> cache;
    return cache.get(n);
}

// A thread's numbers, on a cache line (the kernel likes that)
template <class T> class Scratch {
public:
    explicit Scratch(size_t count) : raw_(count + 64 / sizeof(T)) {
        void* p = raw_.data();
        size_t space = raw_.size() * sizeof(T);
        std::align(64, count * sizeof(T), p, space);
        data_ = static_cast<T*>(p);
    }
    T* data() { return data_; }

private:
    std::vector<T> raw_;
    T* data_ = nullptr;
};

// `body(begin, end, part)` over [0, count) in `parts` pieces of whole rows, the caller's thread doing the first. The
// first exception thrown comes out of here, after every thread has stopped.
template <class F> void parallel_rows(long long count, int threads, F body) {
    const long long parts = std::max<long long>(1, std::min<long long>(threads, count));
    if (parts == 1) {
        if (count) body(0, count, 0);
        return;
    }
    std::exception_ptr failure;
    std::mutex failure_mutex;
    auto run = [&](long long part) {
        try {
            body(count * part / parts, count * (part + 1) / parts, static_cast<int>(part));
        } catch (...) {
            std::lock_guard<std::mutex> lock(failure_mutex);
            if (!failure) failure = std::current_exception();
        }
    };
    std::vector<std::thread> others;
    others.reserve(static_cast<size_t>(parts - 1));
    try {
        for (long long part = 1; part < parts; part++) others.emplace_back(run, part);
    } catch (...) {   // (no thread to be had: do the rest here)
        for (long long part = static_cast<long long>(others.size()) + 1; part < parts; part++) run(part);
    }
    run(0);
    for (auto& t : others) t.join();
    if (failure) std::rethrow_exception(failure);
}

// `rows` transforms of `n` points: x and out as rows of n complex (interleaved re, im); out may be x
template <class T> void complex_rows(const T* x, T* out, long long rows, long long n, bool inverse, T scale, int threads) {
    const auto plan = complex_plan<T>(n);
    const auto& kernels = fft_kernels();
    parallel_rows(rows, threads, [&](long long begin, long long end, int) {
        Scratch<T> work(static_cast<size_t>(4 * n));
        for (long long r = begin; r < end; r++)
            pysdrlib::fft::transform(kernels, *plan, x + 2 * r * n, inverse, scale, work.data(), out + 2 * r * n);
    });
}

// `rows` transforms of `n` real samples: x rows of n, out rows of n/2 + 1 complex
template <class T> void real_rows(const T* x, T* out, long long rows, long long n, T scale, int threads) {
    const auto plan = real_plan<T>(n);
    const auto& kernels = fft_kernels();
    parallel_rows(rows, threads, [&](long long begin, long long end, int) {
        Scratch<T> work(static_cast<size_t>(3 * n));
        for (long long r = begin; r < end; r++)
            pysdrlib::fft::transform_real(kernels, *plan, x + r * n, scale, work.data(), out + 2 * r * (n / 2 + 1));
    });
}

// The inverse of that: rows of n/2 + 1 complex bins to rows of n real samples (the imaginary parts of the first and last
// bin count for nothing, as numpy's). Made as a complex transform of the bins and their mirror: no faster than one
template <class T> void inverse_real_rows(const T* x, T* out, long long rows, long long n, T scale, int threads) {
    const auto plan = complex_plan<T>(n);
    const auto& kernels = fft_kernels();
    const long long bins = n / 2 + 1;
    parallel_rows(rows, threads, [&](long long begin, long long end, int) {
        Scratch<T> work(static_cast<size_t>(4 * n));
        Scratch<T> full(static_cast<size_t>(2 * n));
        T* f = full.data();
        for (long long r = begin; r < end; r++) {
            const T* row = x + 2 * r * bins;
            std::memcpy(f, row, sizeof(T) * 2 * static_cast<size_t>(bins));
            for (long long k = 1; k < n - bins + 1; k++) {   // X[n - k] = conj(X[k])
                f[2 * (n - k)] = row[2 * k];
                f[2 * (n - k) + 1] = -row[2 * k + 1];
            }
            pysdrlib::fft::transform(kernels, *plan, f, true, scale, work.data(), f);
            T* o = out + r * n;
            for (long long m = 0; m < n; m++) o[m] = f[2 * m];
        }
    });
}

enum class Frames { complex = 0, power = 1, sum = 2 };

// The spectra of `frames` windows of `n` points, `hop` apart in one block of complex samples: each frame times `window`
// (n numbers; null: none), transformed, and with 0 Hz at the middle where `shift`: done before the transform, by the sign
// of every other window value (a shift by n/2 bins is (-1)^k in time), so it costs nothing (n is a multiple of 8). out: complex frames x n (Frames::complex), power |X|^2 frames x n, or the power added over the frames: n
// numbers (Frames::sum; added in double precision). `scale` multiplies the spectra (the powers: its square), as `norm` does
template <class T>
void framed(const T* x, long long frames, long long n, long long hop, const T* window, bool shift, Frames kind, T scale,
            T* out, int threads) {
    const auto plan = complex_plan<T>(n);
    const auto& kernels = fft_kernels();
    std::vector<T> taper(static_cast<size_t>(n), T(1));
    if (window) std::copy(window, window + n, taper.begin());
    if (shift)
        for (long long k = 1; k < n; k += 2) taper[static_cast<size_t>(k)] = -taper[static_cast<size_t>(k)];
    const int parts = static_cast<int>(std::max<long long>(1, std::min<long long>(threads, frames)));
    std::vector<std::vector<double>> sums(kind == Frames::sum ? static_cast<size_t>(parts) : 0);
    const T power_scale = static_cast<T>(static_cast<double>(scale) * static_cast<double>(scale));
    parallel_rows(frames, parts, [&](long long begin, long long end, int part) {
        Scratch<T> work(static_cast<size_t>(4 * n));
        Scratch<T> windowed(static_cast<size_t>(2 * n));
        Scratch<T> spectrum(kind == Frames::complex ? 0 : static_cast<size_t>(2 * n));
        T* w = windowed.data();
        const T* t = taper.data();
        double* total = nullptr;
        if (kind == Frames::sum) {
            sums[static_cast<size_t>(part)].assign(static_cast<size_t>(n), 0.0);
            total = sums[static_cast<size_t>(part)].data();
        }
        for (long long f = begin; f < end; f++) {
            const T* in = x + 2 * f * hop;
            for (long long k = 0; k < n; k++) {
                w[2 * k] = in[2 * k] * t[k];
                w[2 * k + 1] = in[2 * k + 1] * t[k];
            }
            if (kind == Frames::complex) {
                T* o = out + 2 * f * n;
                pysdrlib::fft::transform(kernels, *plan, w, false, scale, work.data(), o);
                continue;
            }
            T* s = spectrum.data();
            pysdrlib::fft::transform(kernels, *plan, w, false, T(1), work.data(), s);
            if (kind == Frames::power) {
                T* o = out + f * n;
                for (long long k = 0; k < n; k++) o[k] = (s[2 * k] * s[2 * k] + s[2 * k + 1] * s[2 * k + 1]) * power_scale;
            } else {
                for (long long k = 0; k < n; k++)
                    total[k] += static_cast<double>(s[2 * k]) * s[2 * k] + static_cast<double>(s[2 * k + 1]) * s[2 * k + 1];
            }
        }
    });
    if (kind == Frames::sum) {
        std::vector<double> all(static_cast<size_t>(n), 0.0);
        for (const auto& part : sums)
            for (size_t k = 0; k < part.size(); k++) all[k] += part[k];
        for (long long k = 0; k < n; k++) out[k] = static_cast<T>(all[static_cast<size_t>(k)] * static_cast<double>(power_scale));
    }
}

}  // namespace fftbatch
}  // namespace dsp
}  // namespace hw
