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

    void process(cfloat* x, size_t n) {
        for (Notch& k : notches_) {
            const cfloat step(static_cast<float>(std::cos(k.step)), static_cast<float>(-std::sin(k.step)));   // (down: e^-j...)
            const float r = static_cast<float>(k.r), norm = static_cast<float>((1 + k.r) / 2);
            size_t i = 0;
            while (i < n) {
                const size_t run = std::min<size_t>(n - i, 4096);
                cfloat p(static_cast<float>(std::cos(k.phase)), static_cast<float>(-std::sin(k.phase)));   // (resynced: no drift)
                for (size_t j = 0; j < run; j++, i++) {
                    const cfloat m = x[i] * p;               // the notch's frequency to 0 Hz
                    const cfloat y = m - k.x1 + r * k.y1;    // DC blocked
                    k.x1 = m;
                    k.y1 = y;
                    x[i] = std::conj(p) * (y * norm);        // and back
                    p *= step;
                }
                k.phase = std::fmod(k.phase + k.step * static_cast<double>(run), 2 * kPi);
            }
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
