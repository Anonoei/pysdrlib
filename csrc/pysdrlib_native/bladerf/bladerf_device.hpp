#pragma once

#include <atomic>
#include <cstdint>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "libbladeRF.h"

#include "hardware_threaded.hpp"
#include "hardware_tx.hpp"

// Error codes beyond libbladeRF's own (those are negative: BLADERF_ERR_*)
constexpr int BRF_PY_NOT_FOUND = 2000;
constexpr int BRF_PY_NOT_OPEN = 2001;
constexpr int BRF_PY_INVALID = 2002;
constexpr int BRF_PY_UNSUPPORTED_BOARD = 2003;

// Throws HardwareError(code, "<what>: <libbladeRF's message>") when `code` is a libbladeRF error (negative).
void bladerf_check(int code, const char* what);

using BladeRFInfo = std::map<std::string, std::string>;   // one device: serial, product, manufacturer, backend, bus, address, instance

// Attached bladeRFs, without opening any
std::vector<BladeRFInfo> bladerf_find();

enum class Dir : int { RX = 0, TX = 1 };

class BladeRFDevice : public ThreadedDevice<bladerf*> {
public:
    BladeRFDevice() = default;
    ~BladeRFDevice() override;

    // identifier: a libbladeRF device string ("" the first one; "*:serial=ABC123"). Only the bladeRF 2.0 micro (AD9361) is
    // supported: another board is closed again and refused (BRF_PY_UNSUPPORTED_BOARD)
    void open(const std::string& identifier);

    // The buffers of the next stream (libbladeRF's synchronous interface): how many, of how many samples (a multiple of
    // 1024), and how many of them on USB at once (fewer than there are)
    void set_transfer(unsigned buffers, unsigned samples, unsigned in_flight);

    // SC16 Q11: interleaved signed 16-bit I/Q, 12 significant bits (+-2048 is full scale)
    SampleFormat rx_sample_format() const override { return {SampleKind::Int, 12, 16, false}; }

    // Tuning and gain, per channel. The AD9361 has one synthesizer per direction, so a frequency is shared by a
    // direction's channels
    double set_rate(Dir d, double rate, size_t chan);   // returns the rate the hardware chose
    double rate(Dir d, size_t chan) const;
    std::vector<double> rate_range(Dir d, size_t chan) const;        // lo, hi, step
    void set_freq(Dir d, uint64_t freq, size_t chan);
    uint64_t freq(Dir d, size_t chan) const;
    std::vector<double> freq_range(Dir d, size_t chan) const;        // lo, hi, step
    void set_gain_stage(Dir d, const std::string& stage, int gain, size_t chan);
    int gain_stage(Dir d, const std::string& stage, size_t chan) const;
    std::vector<double> gain_stage_range(Dir d, const std::string& stage, size_t chan) const;   // lo, hi, step
    std::vector<std::string> gain_stages(Dir d, size_t chan) const;
    void set_gain_mode(Dir d, int mode, size_t chan);   // a bladerf_gain_mode; receive only
    int gain_mode(Dir d, size_t chan) const;
    double set_bandwidth(Dir d, double bandwidth, size_t chan);   // returns the bandwidth the hardware chose
    double bandwidth(Dir d, size_t chan) const;
    std::vector<double> bandwidth_range(Dir d, size_t chan) const;   // lo, hi, step
    void set_bias_tee(Dir d, bool enable, size_t chan);
    bool bias_tee(Dir d, size_t chan) const;
    size_t num_channels(Dir d) const;
    std::string rf_port(Dir d, size_t chan) const;
    std::vector<std::string> rf_ports(Dir d, size_t chan) const;
    void set_rf_port(Dir d, const std::string& port, size_t chan);

    // Board
    void set_clock_select(const std::string& name);   // "internal" or "external"
    std::string clock_select() const;
    void set_clock_output(bool enable);
    bool clock_output() const;
    std::map<std::string, std::string> sensors() const;   // rfic_temperature, pll_locked
    std::map<std::string, std::string> info() const;      // serial, board, fpga, firmware, usb_speed...

protected:
    HardwareError not_open_error() const override;
    HardwareError invalid(const std::string& what) const override;
    void check_channels(bool tx, const std::vector<size_t>& channels) const override;
    void open_rx() override;
    void open_tx() override;
    void rx_loop() override;
    void tx_loop() override;
    void close_rx() override;
    void close_tx() override;
    void close_handle(bladerf* dev) override;

private:
    struct Transfer { unsigned buffers, samples, in_flight; };
    Transfer transfer_{128, 16384, 16};   // (until set_transfer: settings.py's)
    size_t active_samples_[2] = {16384, 16384};   // each direction's buffer length, as its stream was set up
    void sync_setup(Dir d, const std::vector<size_t>& channels);
    void module_off(Dir d, const std::vector<size_t>& channels);

    std::atomic<double> rx_rate_{0.0};        // what the stream's sample counter counts in (Hz)
    std::atomic<bool> rx_clock_moved_{false}; // the rate changed: the counter's seconds start again from here
};
