#pragma once

// The receive path every native device shares, run entirely on the driver's streaming thread with no
// Python involved: raw samples -> complex64 -> a ring the consumer drains. Because it never needs the GIL,
// a busy Python thread (a GUI redraw, say) cannot make the driver's callback late and overflow the
// hardware's own buffers.
//
//     RxPipeline rx;
//     rx.configure(format, capacity);        // size the ring (discards pending samples)
//     rx.push(data, valid_bytes);            // driver thread, each transfer
//     rx.read(dst, max_count);               // consumer
//
// The conversion is hardware_convert.hpp's and the ring is hardware_ring.hpp's. With a DDC (configure's `ddc`), each
// transfer goes through pysdrlib's (dsp/ddc.hpp) between the two: the ring holds its output, and counts in its samples.

#include <atomic>
#include <algorithm>
#include <memory>
#include <mutex>
#include <stdexcept>
#include <vector>

#include "dsp/ddc.hpp"
#include "dsp/notch.hpp"
#include "dsp/overload.hpp"
#include "hardware_convert.hpp"
#include "hardware_format.hpp"
#include "hardware_ring.hpp"
#include "hardware_tap.hpp"

namespace hw {

// What a DDC between the conversion and the ring is made for: the stream's rate in and the rate out (0: none)
struct RxDdcSpec {
    double in_rate = 0, out_rate = 0;
    double pass = 0.4, atten_db = 100.0;   // the filter: its passband (of the rate out) and stopband depth
};

class RxPipeline {
public:
    // Sets the capacity in samples (0 drops everything), discarding pending samples and `dropped`, and the DDC (made
    // afresh: nothing pending). The first call also fixes the layout, which a device never changes; it enables the
    // pipeline.
    void configure(const SampleFormat& format, size_t capacity, RxDdcSpec ddc = RxDdcSpec()) {
        if (enabled_) {
            if (!(format == format_)) throw std::logic_error("the sample format of a receiving device cannot change");
        } else {
            check_format(format);
            format_ = format;
        }
        ddc_.reset();
        if (ddc.out_rate > 0 && capacity) {
            ddc_ = std::make_unique<dsp::Ddc>(ddc.in_rate, ddc.out_rate, false, ddc.pass, ddc.atten_db);
            ddc_->set_shift(shift_.load());
        }
        ring_.reset(capacity);
        enabled_.store(true, std::memory_order_release);
    }

    // What is done to the samples besides the DDC: notches on the input (decoded, before the taps and the DDC): at `offset`
    // from the stream's centre [Hz], `width` wide, for a stream at `rate`; and a gain on what goes in the ring (linear)
    void set_notches(const std::vector<dsp::NotchBank::Spec>& specs, double rate) {
        std::lock_guard<std::mutex> lock(fx_m_);
        notches_.set(specs, rate);
        notched_.store(!notches_.empty());
    }
    void set_gain(double linear) { gain_.store(static_cast<float>(linear)); }

    // The input frequency the DDC moves to 0 Hz [Hz, relative to the stream's centre]: from the next transfer
    void set_shift(double hz) { shift_.store(hz); }

    bool enabled() const { return enabled_.load(std::memory_order_acquire); }

    // Taps on the input (hardware_tap.hpp): fed with each transfer as it is decoded, before this stream's own DDC
    void add_tap(std::shared_ptr<RxTap> tap) {
        std::lock_guard<std::mutex> lock(taps_m_);
        taps_.push_back(std::move(tap));
        ntaps_.store(taps_.size());
    }
    void remove_tap(const std::shared_ptr<RxTap>& tap) {
        std::lock_guard<std::mutex> lock(taps_m_);
        taps_.erase(std::remove(taps_.begin(), taps_.end(), tap), taps_.end());
        ntaps_.store(taps_.size());
    }

    void reset_stats() { ring_.reset_stats(); }
    bool first_arrival(Ring::clock::time_point* at, uint64_t* samples) const { return ring_.first_arrival(at, samples); }

    // The input's full-scale samples before a DDC (dsp/overload.hpp): its level, and (over, total) since the last take
    void set_overload_level(double level) { overload_.set_level(level); }
    std::pair<uint64_t, uint64_t> overload() const { return overload_.counts(); }

    // The driver's thread: convert one transfer (`valid_bytes` of raw data) into the ring
    void push(const void* data, size_t valid_bytes) noexcept {
        const size_t bps = format_.bytes_per_sample();
        const unsigned char* src = static_cast<const unsigned char*>(data);
        const bool tapped = ntaps_.load(std::memory_order_relaxed) > 0, notched = notched_.load(std::memory_order_relaxed);
        const float gain = gain_.load(std::memory_order_relaxed);
        if (ddc_ || tapped || notched) {   // (decoded whole, for the DDC, the notches, or the taps and then the ring)
            const size_t n = valid_bytes / bps;
            in_.resize(n);
            decode_samples(format_, src, n, in_.data());
            if (ddc_) overload_.count_complex(reinterpret_cast<const float*>(in_.data()), n);   // (before the notches)
            if (notched) {
                std::lock_guard<std::mutex> lock(fx_m_);
                notches_.process(in_.data(), n);
            }
            if (tapped) {
                std::lock_guard<std::mutex> lock(taps_m_);
                for (auto& tap : taps_) tap->push(in_.data(), n);
            }
            if (!ddc_) {
                ring_.push(n, [&](cfloat* dst, size_t first, size_t count) { emit(dst, in_.data() + first, count, gain); });
                return;
            }
            const double shift = shift_.load();
            if (shift != ddc_->shift()) ddc_->set_shift(shift);
            out_.clear();
            ddc_->process(reinterpret_cast<const float*>(in_.data()), n, out_);
            ring_.push(out_.size(), [&](cfloat* dst, size_t first, size_t count) {
                emit(dst, out_.data() + first, count, gain);
            });
            return;
        }
        ring_.push(valid_bytes / bps, [&](cfloat* dst, size_t first, size_t count) {   // whole samples only
            decode_samples(format_, src + first * bps, count, dst);
            if (gain != 1.0f) scale(dst, count, gain);
        });
    }

    // `count` samples to the ring, with the gain
    static void emit(cfloat* dst, const cfloat* src, size_t count, float gain) {
        if (gain == 1.0f) {
            std::copy_n(src, count, dst);
        } else {
            for (size_t i = 0; i < count; i++) dst[i] = src[i] * gain;
        }
    }
    static void scale(cfloat* x, size_t count, float gain) {
        for (size_t i = 0; i < count; i++) x[i] *= gain;
    }

    size_t available() const { return ring_.available(); }
    size_t read(cfloat* dst, size_t max_count, uint64_t* first = nullptr) { return ring_.read(dst, max_count, first); }
    size_t wait(size_t n, double timeout) { return ring_.wait(n, timeout); }
    // `n` samples of the stream lost (with a DDC: what it would have made of them, and of what it had pending)
    void skip(size_t n) {
        if (ntaps_.load(std::memory_order_relaxed)) {
            std::lock_guard<std::mutex> lock(taps_m_);
            for (auto& tap : taps_) tap->skip(n);
        }
        ring_.skip(ddc_ ? static_cast<size_t>(ddc_->skip(n)) : n);
    }
    size_t discard() { return ring_.discard(); }
    // The next sample of the stream was taken at `t`. With a DDC the next one out is from earlier: what it has pending,
    // and its filters' delay, come before it
    void stamp(double t) { ring_.stamp(ddc_ ? t - (ddc_->pending() + ddc_->delay()) / ddc_->in_rate() : t); }
    std::vector<std::pair<uint64_t, double>> take_stamps() { return ring_.take_stamps(); }
    RingStats stats() const { return ring_.stats(); }

private:
    Ring ring_;
    std::atomic<bool> enabled_{false};
    dsp::Overload overload_;
    std::mutex fx_m_;
    dsp::NotchBank notches_;
    std::atomic<bool> notched_{false};
    std::atomic<float> gain_{1.0f};
    std::mutex taps_m_;
    std::vector<std::shared_ptr<RxTap>> taps_;
    std::atomic<size_t> ntaps_{0};
    std::unique_ptr<dsp::Ddc> ddc_;              // (the driver's thread's, between configures)
    std::vector<cfloat> in_, out_;
    std::atomic<double> shift_{0.0};
    SampleFormat format_{SampleKind::Float, 32, 32, false};   // fixed once enabled
};

}  // namespace hw
