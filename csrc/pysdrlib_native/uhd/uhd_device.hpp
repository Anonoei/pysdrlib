#pragma once

#include <array>
#include <atomic>
#include <chrono>
#include <cstdint>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "hardware_threaded.hpp"
#include "hardware_tx.hpp"
#include "uhd_shim.h"

// Error codes beyond UHD's own (see uhd_shim.h for the shim's)
constexpr int UHD_PY_NOT_FOUND = 2000;
constexpr int UHD_PY_NOT_OPEN = 2001;
constexpr int UHD_PY_INVALID = 2002;

// Throws HardwareError(code, "<what>: <UHD's message>") when `code` is non-zero.
void uhd_check(int code, const ushim* s, const char* what);

using UHDAddress = std::map<std::string, std::string>;   // one device: type, serial, name, product...

// Attached USRPs; `args` narrows the search (UHD device address string)
std::vector<UHDAddress> uhd_find(const std::string& args = "");

enum class Dir : int { RX = 0, TX = 1 };

class UHDDevice : public ThreadedDevice<ushim*> {
public:
    UHDDevice() = default;
    ~UHDDevice() override;

    void open(const std::string& args);

    // Around a change the receive stream can't run through (the master clock, or the rate of several channels):
    // pause_rx stops a running stream, resume_rx starts it again. The queues stay as they are, and what went by in
    // between is put into them as lost samples, so readers see a gap. stop_rx in between ends it
    // start_rx, with the first sample at `seconds` of the device's time
    void start_rx_at(double seconds);
    // start_tx, with the first sample leaving at `seconds` of the device's time
    void start_tx_at(double seconds);
    void pause_rx();
    void resume_rx();
    void stop_rx() override;

    // UHD delivers (and takes) sc16: interleaved signed 16-bit I/Q
    SampleFormat rx_sample_format() const override { return {SampleKind::Int, 16, 16, false}; }

    uint64_t tx_async_errors() const override { return tx_async_errors_.load(); }

    // Tuning and gain, per channel
    void set_rate(Dir d, double rate, size_t chan);
    double rate(Dir d, size_t chan) const;
    std::vector<std::vector<double>> rate_ranges(Dir d, size_t chan) const;
    void set_freq(Dir d, double freq, size_t chan);
    double freq(Dir d, size_t chan) const;
    std::pair<double, double> freq_range(Dir d, size_t chan) const;
    void set_gain(Dir d, double gain, size_t chan);
    double gain(Dir d, size_t chan) const;
    std::vector<double> gain_range(Dir d, size_t chan) const;   // lo, hi, step
    void set_agc(bool enable, size_t chan);
    void set_bandwidth(Dir d, double bw, size_t chan);
    double bandwidth(Dir d, size_t chan) const;
    std::pair<double, double> bandwidth_range(Dir d, size_t chan) const;
    void set_antenna(Dir d, const std::string& name, size_t chan);
    std::string antenna(Dir d, size_t chan) const;
    std::vector<std::string> antennas(Dir d, size_t chan) const;
    void set_dc_offset(bool enable, size_t chan);
    void set_iq_balance(bool enable, size_t chan);
    size_t num_channels(Dir d) const;
    std::map<std::string, std::string> sensors(Dir d, size_t chan) const;

    // Motherboard
    void set_master_clock_rate(double rate);
    double master_clock_rate() const;
    void set_clock_source(const std::string& name);
    std::string clock_source() const;
    std::vector<std::string> clock_sources() const;
    void set_time_source(const std::string& name);
    std::string time_source() const;
    std::vector<std::string> time_sources() const;
    double time_now() const;
    void set_time_now(double seconds);
    void set_time_next_pps(double seconds);
    std::map<std::string, std::string> mboard_sensors() const;
    std::map<std::string, std::string> info() const;

protected:
    HardwareError not_open_error() const override;
    HardwareError invalid(const std::string& what) const override;
    void check_channels(bool tx, const std::vector<size_t>& channels) const override;
    void open_rx() override;
    void open_tx() override;
    void rx_loop() override;
    void tx_loop() override;
    void request_rx_stop() override;
    void close_rx() override;
    void close_tx() override;
    void close_handle(ushim* s) override;

private:
    void rx_prime(size_t max_samps);

    size_t rx_max_samps_ = 0, tx_max_samps_ = 0;
    std::atomic<uint64_t> tx_async_errors_{0};
    std::atomic<double> rx_rate_{0.0};        // what the receive timestamps are counted in
    std::atomic<bool> rx_clock_moved_{false}; // the rate or the device time changed: don't compare timestamps across it
    size_t rx_streamed_ = 0;   // channels of the last receive stream (0: none yet)
    double rx_multi_rate_ = 0.0;   // the rate of the last one of several channels
    bool rx_paused_ = false;                    // (under life_)
    double rx_start_at_ = -1;                   // the device time the next stream starts at (negative: now); under life_
    double tx_start_at_ = -1;                   // ... the next transmit stream (under life_), kept for its thread in tx_first_at_
    double tx_first_at_ = -1;
    std::atomic<bool> rx_resuming_{false};      // the next stream continues the last: count what went by
    // Where the last stream got to (the receive thread's; read by the next one, after a join)
    std::chrono::steady_clock::time_point rx_last_delivery_{};
    int64_t rx_next_full_ = 0;
    double rx_next_frac_ = 0;
    bool rx_next_known_ = false;
};
