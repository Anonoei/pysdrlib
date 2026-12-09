#pragma once

// How often the receiver's input (before a DDC) is at full scale: an overloaded ADC. What a DDC makes of it hides that:
// a strong signal outside the band it keeps still clips the converter, and its distortion lands inside the band, while
// the samples the DDC delivers look clean. `find_gain` reads this to stop at the gain where the input clips.

#include <atomic>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <utility>

namespace hw::dsp {

class Overload {
public:
    // A sample at or beyond `level` of full scale (I or Q, as complex samples; the value, as real ones) is over it
    void set_level(double level) { level_.store(static_cast<float>(level)); }

    // `n` real samples
    void count_real(const float* x, size_t n) noexcept {
        const float level = level_.load(std::memory_order_relaxed);
        size_t over = 0;
        for (size_t i = 0; i < n; i++) over += std::fabs(x[i]) >= level;
        add(over, n);
    }
    // `n` complex samples, interleaved I/Q
    void count_complex(const float* x, size_t n) noexcept {
        const float level = level_.load(std::memory_order_relaxed);
        size_t over = 0;
        for (size_t i = 0; i < n; i++) over += (std::fabs(x[2 * i]) >= level) | (std::fabs(x[2 * i + 1]) >= level);
        add(over, n);
    }

    // (over, total): the samples counted so far, never reset (a reader keeps what it saw last, and takes the difference)
    std::pair<uint64_t, uint64_t> counts() const noexcept { return {over_.load(), total_.load()}; }

private:
    void add(size_t over, size_t n) noexcept {
        over_.fetch_add(over, std::memory_order_relaxed);
        total_.fetch_add(n, std::memory_order_relaxed);
    }
    std::atomic<float> level_{0.98f};
    std::atomic<uint64_t> over_{0}, total_{0};
};

}  // namespace hw::dsp
