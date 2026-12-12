#pragma once

// Notches for a complex stream: a strong signal at a known frequency (a pager, a broadcast carrier) taken out before
// anything decimates it. Each is a one-pole DC blocker at the notch's frequency: the stream mixed down to put it at
// 0 Hz, the DC removed, and mixed back. Cost: a few nanoseconds a sample for each.

#include <algorithm>
#include <cmath>
#include <complex>
#include <vector>

namespace hw::dsp {

constexpr double kPi = 3.14159265358979323846;   // (M_PI is not in MSVC's <cmath>)

class NotchBank {
public:
    using cfloat = std::complex<float>;

    struct Spec {
        double offset;   // [Hz] from the stream's centre
        double width;    // [Hz] -3 dB wide
    };

    // Replaces the notches (their state starts again); `rate`: the stream's [S/s]
    void set(const std::vector<Spec>& specs, double rate) {
        notches_.clear();
        for (const Spec& s : specs) {
            if (!(rate > 0) || !(s.width > 0) || std::abs(s.offset) >= rate / 2) continue;   // (outside the band: nothing there)
            Notch n;
            n.step = 2 * kPi * s.offset / rate;
            n.r = std::clamp(1.0 - kPi * s.width / rate, 0.0, 0.999999999);
            notches_.push_back(n);
        }
    }
    bool empty() const { return notches_.empty(); }

    // (The complex products are written out and the filter's state kept in locals: std::complex's operator* checks each
    // result for NaN, to recover infinities, and the state would be stored through the struct at every sample)
    void process(cfloat* x, size_t n) {
        float* v = reinterpret_cast<float*>(x);   // interleaved I/Q
        for (Notch& k : notches_) {
            const float sr = static_cast<float>(std::cos(k.step)), si = static_cast<float>(-std::sin(k.step));   // (down: e^-j...)
            const float r = static_cast<float>(k.r), norm = static_cast<float>((1 + k.r) / 2);
            float x1r = k.x1.real(), x1i = k.x1.imag(), y1r = k.y1.real(), y1i = k.y1.imag();
            size_t i = 0;
            while (i < n) {
                const size_t run = std::min<size_t>(n - i, 4096);
                float pr = static_cast<float>(std::cos(k.phase)), pi = static_cast<float>(-std::sin(k.phase));   // (resynced: no drift)
                for (size_t j = 0; j < run; j++, i++) {
                    const float xr = v[2 * i], xi = v[2 * i + 1];
                    const float mr = xr * pr - xi * pi, mi = xr * pi + xi * pr;   // the notch's frequency to 0 Hz
                    const float yr = mr - x1r + r * y1r, yi = mi - x1i + r * y1i;   // DC blocked
                    x1r = mr, x1i = mi;
                    y1r = yr, y1i = yi;
                    const float wr = yr * norm, wi = yi * norm;
                    v[2 * i] = pr * wr + pi * wi;      // and back (by the conjugate)
                    v[2 * i + 1] = pr * wi - pi * wr;
                    const float turned = pr * sr - pi * si;
                    pi = pr * si + pi * sr;
                    pr = turned;
                }
                k.phase = std::fmod(k.phase + k.step * static_cast<double>(run), 2 * kPi);
            }
            k.x1 = {x1r, x1i};
            k.y1 = {y1r, y1i};
        }
    }

private:
    struct Notch {
        double step = 0, r = 0, phase = 0;
        cfloat x1{0, 0}, y1{0, 0};
    };
    std::vector<Notch> notches_;
};

}  // namespace hw::dsp
