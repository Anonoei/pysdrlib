#pragma once

// Generic, device-agnostic pieces shared by every C++ driver wrapper.
// Device-specific wrappers live in their own folder next to this one: csrc/pysdrlib_native/<device>/.

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <map>
#include <memory>
#include <cstdint>
#include <mutex>
#include <optional>
#include <thread>
#include <stdexcept>
#include <string>

#include "hardware_format.hpp"
#include "hardware_rx.hpp"
#include "hardware_tx.hpp"

// Error carrying the vendor library's numeric error code.
class HardwareError : public std::runtime_error {
public:
    HardwareError(int code, const std::string& what)
        : std::runtime_error(what), code_(code) {}
    int code() const noexcept { return code_; }
private:
    int code_;
};

// Owns a native device handle. Child classes implement open/close, streaming and the device-specific
// controls; they report failures by throwing HardwareError. Everything the Python bindings need to
// treat devices alike (see hardware_pybind.hpp) is in this interface.
template <typename HandleT>
class HardwareDevice {
public:
    HardwareDevice() = default;
    HardwareDevice(const HardwareDevice&) = delete;
    HardwareDevice& operator=(const HardwareDevice&) = delete;
    virtual ~HardwareDevice() = default;

    virtual void close() = 0;
    bool is_open() const { return handle_ != nullptr; }

    // Layout of the raw receive stream (what the driver hands `dispatch_rx`)
    virtual SampleFormat rx_sample_format() const = 0;

    // Receive: each transfer is converted to complex64 and queued on the streaming thread, without Python.
    // `samples` is how many the queue holds before it drops the oldest.
    //
    // A device streaming several channels at once queues each in its own slot (slot k: the k-th channel of the
    // stream); everything else uses slot 0. Its driver serves slot 0 first, each time round (dispatch_rx, skip_rx and
    // stamp_rx alike): the queues are resized all at once, possibly between two of those calls, and the other slots
    // take nothing more until slot 0 has been served, so equal indices stay the same instant.
    // Returns the index slot 0's stream had reached (its stats' `total`) when the queues were discarded: nothing is
    // queued between that count and the new queues.
    static constexpr size_t MAX_RX_SLOTS = 8;
    uint64_t set_rx_buffer(size_t samples, size_t slots = 1) {
        if (slots < 1 || slots > MAX_RX_SLOTS) throw std::invalid_argument("rx slots must be 1-" + std::to_string(MAX_RX_SLOTS));
        std::lock_guard<std::mutex> gate(rx_gate_);
        const uint64_t reached = rx_[0].stats().total;
        for (size_t k = 0; k < MAX_RX_SLOTS; k++)
            if (k < slots || rx_[k].enabled()) rx_[k].configure(rx_sample_format(), k < slots ? samples : 0, rx_ddc_);
        rx_slots_ = slots;
        rx_begun_ = false;
        ++rx_generation_;
        return reached;
    }
    // A DDC (dsp/ddc.hpp) between each queue and the stream, from the next set_rx_buffer: the stream's rate in, and the
    // rate out (at most the one in). Returns the rate it makes: that one. out_rate 0: none
    double set_rx_ddc(double in_rate, double out_rate) {
        if (out_rate <= 0) {
            rx_ddc_ = {};
            return in_rate;
        }
        if (!(in_rate > 0) || out_rate > in_rate) throw std::invalid_argument("a DDC's rate out is at most its rate in");
        rx_ddc_ = {in_rate, out_rate, rx_filter_.pass, rx_filter_.atten_db};
        return out_rate;
    }
    // The DDC's filter, from the next set_rx_buffer: the passband's edge (0.25-0.46 of the rate out) and the stopband's
    // depth (40-140 dB)
    virtual void set_rx_filter(double pass, double atten_db) {
        if (!(pass >= 0.25 && pass <= 0.46)) throw std::invalid_argument("the passband is 0.25 to 0.46 of the rate out");
        if (!(atten_db >= 40 && atten_db <= 140)) throw std::invalid_argument("the stopband is 40 to 140 dB down");
        rx_filter_ = {0, 0, pass, atten_db};
        if (rx_ddc_.out_rate > 0) rx_ddc_ = {rx_ddc_.in_rate, rx_ddc_.out_rate, pass, atten_db};
    }
    const hw::RxDdcSpec& rx_filter() const { return rx_filter_; }
    // What the DDC moves to 0 Hz [Hz from the stream's centre], at once (from each queue's next transfer)
    void set_rx_shift(double hz) { for (auto& r : rx_) r.set_shift(hz); }
    // Taps (hardware_tap.hpp): another DDC on slot `slot`'s stream, with its own centre (`offset` from the stream's) and rate,
    // into a queue of its own (`capacity` samples). `in_rate` is the rate the stream has as the pipeline gets it. Returns
    // the tap's number. A tap stays until it is removed; `retarget_rx_tap` makes it again for a new `in_rate` (the stream's
    // rate changed), discarding what it had queued
    size_t add_rx_tap(size_t slot, double in_rate, double out_rate, double offset, double pass, double atten_db, size_t capacity) {
        if (slot >= MAX_RX_SLOTS) throw std::invalid_argument("no such receive slot");
        auto tap = std::make_shared<hw::RxTap>(in_rate, out_rate, offset, pass, atten_db, capacity);
        std::lock_guard<std::mutex> lock(taps_m_);
        const size_t id = ++tap_ids_;
        taps_[id] = {slot, tap, pass, atten_db, capacity};
        rx_[slot].add_tap(tap);
        return id;
    }
    void retarget_rx_tap(size_t id, double in_rate, double out_rate, double pass, double atten_db) {
        std::lock_guard<std::mutex> lock(taps_m_);
        auto& t = tap_at(id);
        auto fresh = std::make_shared<hw::RxTap>(in_rate, out_rate, t.tap->offset(), pass, atten_db, t.capacity);
        rx_[t.slot].remove_tap(t.tap);
        rx_[t.slot].add_tap(fresh);
        t.tap = fresh;
        t.pass = pass;
        t.atten_db = atten_db;
    }
    void remove_rx_tap(size_t id) {
        std::lock_guard<std::mutex> lock(taps_m_);
        auto it = taps_.find(id);
        if (it == taps_.end()) return;
        rx_[it->second.slot].remove_tap(it->second.tap);
        taps_.erase(it);
    }
    std::shared_ptr<hw::RxTap> rx_tap(size_t id) {
        std::lock_guard<std::mutex> lock(taps_m_);
        return tap_at(id).tap;
    }

    // Notches (dsp/notch.hpp) on the stream as the driver gives it: each (offset from its centre [Hz], width [Hz]), for a
    // stream at `rate`; replaces the last. And a gain (linear) on what each queue gets
    void set_rx_notches(const std::vector<std::pair<double, double>>& notches, double rate) {
        std::vector<hw::dsp::NotchBank::Spec> specs;
        for (const auto& [offset, width] : notches) specs.push_back({offset, width});
        for (auto& r : rx_) r.set_notches(specs, rate);
    }
    void set_rx_gain_linear(double gain) { for (auto& r : rx_) r.set_gain(gain); }

    // The input at full scale before a DDC: the level counting as full scale (a fraction of it), and each slot's
    // (over, total) counted so far. Only with a DDC counts (without, the samples read are the input)
    virtual void set_rx_overload_level(double level) { for (auto& r : rx_) r.set_overload_level(level); }
    virtual std::pair<uint64_t, uint64_t> rx_overload(size_t slot = 0) const { return rx_.at(slot).overload(); }

    // How many times the queues have been (re)sized: a driver that stamps its stream (stamp_rx) stamps it again when
    // this changes, as a resize discards the stamps
    uint64_t rx_generation() const { return rx_generation_.load(); }
    // Discard what a slot has queued (gaps and all); returns how many samples
    size_t flush_rx(size_t slot = 0) { return rx_.at(slot).discard(); }
    size_t rx_slots() const { return rx_slots_; }
    void reset_rx_stats() { for (auto& r : rx_) r.reset_stats(); }
    size_t rx_available(size_t slot = 0) const { return rx_.at(slot).available(); }
    size_t read_rx(hw::cfloat* dst, size_t max_count, uint64_t* first = nullptr, size_t slot = 0) { return rx_.at(slot).read(dst, max_count, first); }
    // Block (GIL released by the binding) until `samples` are queued or `timeout` seconds pass; returns how many are
    size_t wait_rx(size_t samples, double timeout, size_t slot = 0) { return rx_.at(slot).wait(samples, timeout); }
    // The driver's thread: `samples` were lost before reaching us (the hardware said so); readers see the gap
    void skip_rx(size_t samples, size_t slot = 0) const {
        if (slot >= MAX_RX_SLOTS) return;
        std::lock_guard<std::mutex> gate(rx_gate_);
        if (serve_rx(slot)) rx_[slot].skip(samples);
    }
    // The driver's thread: the next sample delivered to `slot` was taken at `t` seconds by the radio's own clock (a
    // hardware timestamp: UHD's time_spec). Call it whenever that clock and the sample count part (the first packet,
    // after an overflow, a rate change); readers extrapolate from each at the sample rate (RxMeta.hw_time)
    void stamp_rx(double t, size_t slot = 0) const {
        if (slot >= MAX_RX_SLOTS) return;
        std::lock_guard<std::mutex> gate(rx_gate_);
        if (serve_rx(slot)) rx_[slot].stamp(t);
    }
    std::vector<std::pair<uint64_t, double>> take_rx_stamps(size_t slot = 0) { return rx_.at(slot).take_stamps(); }
    hw::RingStats rx_stats(size_t slot = 0) const { return rx_.at(slot).stats(); }

    // Start receiving `delay` seconds from now, to the microsecond: the wait is here, without the GIL, ending in a spin.
    // Starting is timed as it is, as `rx_start_latency` needs (the plain `start_rx` of the binding marks it too)
    void start_rx_after(double delay) {
        using clock = std::chrono::steady_clock;
        const auto deadline = clock::now() + std::chrono::duration_cast<clock::duration>(std::chrono::duration<double>(std::max(0.0, delay)));
        constexpr auto SPIN = std::chrono::microseconds(300);
        if (deadline - clock::now() > SPIN) std::this_thread::sleep_until(deadline - SPIN);
        while (clock::now() < deadline) {}
        mark_rx_start();
        start_rx();
    }
    void mark_rx_start() { rx_start_ns_.store(std::chrono::steady_clock::now().time_since_epoch().count()); }
    // From the last start to the first samples delivered (slot's stream): seconds, and the samples of that first
    // delivery (a block ends when it is delivered: what the radio began to sample is about that many before it). None
    // before any arrived
    std::optional<std::pair<double, uint64_t>> rx_start_latency(size_t slot = 0) const {
        std::chrono::steady_clock::time_point at;
        uint64_t n = 0;
        const int64_t began = rx_start_ns_.load();
        if (!began || !rx_.at(slot).first_arrival(&at, &n)) return std::nullopt;
        const double seconds = std::chrono::duration<double>(at - std::chrono::steady_clock::time_point(
            std::chrono::steady_clock::duration(began))).count();
        return std::make_pair(seconds, n);
    }

    virtual void start_rx() = 0;
    virtual void stop_rx() = 0;
    virtual bool is_streaming() const = 0;

    // Transmit (a transmitter overrides start_tx/stop_tx/is_transmitting/tx_error; see hw::bind_tx). Python writes
    // complex64 into a queue per channel slot; the driver's transmit thread or callback reads it and encodes to the
    // hardware's format without the GIL. Several channels go out sample for sample together (slot k: the k-th channel).
    static constexpr size_t MAX_TX_SLOTS = 4;
    void set_tx_buffer(size_t samples) { for (auto& q : tx_) q.configure(samples); }
    // Hold what is written back for `delay` seconds from now (after set_tx_buffer, before start_tx): the stream may be
    // started early, and its first sample is sent then (see TxQueue::hold_for)
    void hold_tx(double delay) { for (auto& q : tx_) q.hold_for(delay); }
    // Queue up to `n` samples, waiting up to `timeout` seconds (see hw::unlimited) for room; returns how many. Returns
    // early when the stream is stopped, or has died (tx_died: every queue is then closed)
    size_t write_tx(const hw::cfloat* src, size_t n, double timeout, size_t slot = 0) {
        using clock = std::chrono::steady_clock;
        constexpr double SLICE = 0.1;
        hw::TxQueue& q = tx_.at(slot);
        const bool forever = hw::unlimited(timeout);
        const auto start = clock::now();
        size_t done = 0;
        for (;;) {
            double left = SLICE;
            if (!forever) left = timeout - std::chrono::duration<double>(clock::now() - start).count();
            done += q.write(src + done, n - done, left > 0 ? std::min(left, SLICE) : 0.0);
            if (done == n || q.closed() || q.capacity() == 0) break;
            if (tx_died()) {
                for (auto& each : tx_) each.close();
                break;
            }
            if (!forever && !(left > SLICE)) break;   // that was the last of the time
        }
        return done;
    }
    hw::TxQueue::Stats tx_stats(size_t slot = 0) const { return tx_.at(slot).stats(); }
    virtual void start_tx() { throw std::logic_error("this device cannot transmit"); }
    virtual void stop_tx() {}
    virtual bool is_transmitting() const { return false; }
    virtual std::string tx_error() const { return ""; }              // non-empty if the transmit stream died under us
    virtual uint64_t tx_async_errors() const { return 0; }           // transmit problems the hardware reported

    // What a driver's streaming thread calls with each buffer: queues it (see set_rx_buffer), or returns -1 (stop
    // streaming) when there is no queue. Public so tests can drive the real path without hardware.
    int dispatch_rx(const void* data, size_t valid_bytes, size_t slot = 0) const {
        if (slot < MAX_RX_SLOTS && rx_[slot].enabled()) {
            std::lock_guard<std::mutex> gate(rx_gate_);
            if (serve_rx(slot)) rx_[slot].push(data, valid_bytes);
            return 0;
        }
        return -1;
    }

protected:
    // True when the transmit stream ended with nothing to close its queues. A driver whose transmit thread closes them
    // itself as it exits needn't say; one fed by a vendor library's callback, which just stops being called, must
    virtual bool tx_died() const { return false; }

    // The handle, or a HardwareError (see not_open_error) if the device isn't open
    HandleT require() const {
        if (!handle_) throw not_open_error();
        return handle_;
    }
    virtual HardwareError not_open_error() const = 0;

    HandleT handle_ = nullptr;
    mutable std::array<hw::RxPipeline, MAX_RX_SLOTS> rx_;
    std::array<hw::TxQueue, MAX_TX_SLOTS> tx_;
    std::atomic<int64_t> rx_start_ns_{0};   // (steady clock) when the last start began
    size_t rx_slots_ = 1;
    struct TapEntry {
        size_t slot;
        std::shared_ptr<hw::RxTap> tap;
        double pass, atten_db;
        size_t capacity;
    };
    TapEntry& tap_at(size_t id) {
        auto it = taps_.find(id);
        if (it == taps_.end()) throw std::invalid_argument("no such tap (removed?)");
        return it->second;
    }
    std::mutex taps_m_;
    std::map<size_t, TapEntry> taps_;
    size_t tap_ids_ = 0;
    hw::RxDdcSpec rx_ddc_;   // (set_rx_ddc)
    hw::RxDdcSpec rx_filter_;   // (set_rx_filter: only its filter)
    // A driver holds this in start, stop and close (and in whatever else uses the handle that close() frees), as they can
    // come from different threads. Its streaming threads and callbacks must never take it: stop and close wait for them
    mutable std::recursive_mutex life_;

private:
    // Under rx_gate_: whether `slot` takes what it is being given (see set_rx_buffer)
    bool serve_rx(size_t slot) const {
        if (slot == 0) rx_begun_ = true;
        return rx_begun_;
    }

    mutable std::mutex rx_gate_;      // between a resize of all the queues and the driver's thread filling one
    mutable bool rx_begun_ = false;   // slot 0 has been served since the last resize
    std::atomic<uint64_t> rx_generation_{0};
};
