#pragma once

// A tap on a receive stream: another DDC on the same input, with its own centre (an offset from the stream's) and rate,
// into a queue of its own. One radio, several channels at once (an FM band and an airband channel from one RTL-SDR).
//
//     auto tap = std::make_shared<RxTap>(in_rate, out_rate, offset, pass, atten_db, capacity);
//     pipeline.add_tap(tap);          // the driver's thread feeds it with each transfer
//     tap->read(dst, n, &first);      // the consumer

#include <atomic>
#include <memory>
#include <vector>

#include "dsp/ddc.hpp"
#include "hardware_ring.hpp"

namespace hw {

class RxTap {
public:
    // in_rate: the stream's, as the pipeline gets it (complex). Throws std::invalid_argument for rates the DDC doesn't make
    RxTap(double in_rate, double out_rate, double offset, double pass, double atten_db, size_t capacity)
        : ddc_(in_rate, out_rate, false, pass, atten_db), offset_(offset) {
        ddc_.set_shift(offset);
        ring_.reset(capacity);
    }

    // The driver's thread: `n` complex samples (interleaved I/Q floats)
    void push(const cfloat* x, size_t n) {
        const double shift = offset_.load();
        if (shift != ddc_.shift()) ddc_.set_shift(shift);
        out_.clear();
        ddc_.process(reinterpret_cast<const float*>(x), n, out_);
        ring_.push(out_.size(), [&](cfloat* dst, size_t first, size_t count) { std::copy_n(out_.data() + first, count, dst); });
    }
    // `n` samples of the stream were lost: what the DDC would have made of them, and of what it had pending, are a gap
    void skip(size_t n) { ring_.skip(static_cast<size_t>(ddc_.skip(n))); }

    // Where the tap is centred, from the stream's centre [Hz]: from the next transfer
    void set_offset(double hz) { offset_.store(hz); }
    double offset() const { return offset_.load(); }
    double out_rate() const { return ddc_.out_rate(); }
    double in_rate() const { return ddc_.in_rate(); }

    size_t available() const { return ring_.available(); }
    size_t read(cfloat* dst, size_t max_count, uint64_t* first = nullptr) { return ring_.read(dst, max_count, first); }
    size_t wait(size_t n, double timeout) { return ring_.wait(n, timeout); }
    size_t discard() { return ring_.discard(); }
    RingStats stats() const { return ring_.stats(); }

private:
    dsp::Ddc ddc_;
    Ring ring_;
    std::atomic<double> offset_;
    std::vector<cfloat> out_;
};

}  // namespace hw
