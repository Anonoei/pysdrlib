#pragma once

#include <atomic>
#include <chrono>
#include <cstdint>
#include <memory>
#include <optional>
#include <string>
#include <vector>

#include "RadioHandler.h"
#include "hardware_wrapper.hpp"

enum ExtIOErrorCode {
    EXTIO_ERROR_INVALID_PARAM = -2,
    EXTIO_ERROR_NOT_FOUND = -5,
    EXTIO_ERROR_NOT_OPEN = -6,
};

// Core's USB enumeration: number of SDDC devices (bootloader or running) attached; -1 if USB failed.
// Needs no permissions to the device.
extern "C" int usb_device_count_devices();

class ExtIODdc;

// Wraps ExtIO_sddc's RadioHandlerClass (BBRF103, RX888 and its mkII/mkIII, RX999, HF103...). The handler streams the ADC's
// real samples off USB and controls the radio; the DDC that makes I/Q of them is pysdrlib's (ExtIODdc, on
// include/dsp/ddc.hpp), which the handler is given in place of upstream's.
class ExtIODevice : public HardwareDevice<RadioHandlerClass*> {
public:
    ExtIODevice();   // (both in the .cpp, where ExtIODdc is complete)
    ~ExtIODevice() override;

    // Finds the device, uploads its firmware and initializes the radio
    void open();
    // An RX888 mkII that isn't there, for tests: the handler and the DDC as with one, given a tone at `tone_hz` as the
    // ADC sees it (the antenna's frequency on HF, the tuner's IF, 4.57 MHz mirrored, on VHF) of `amplitude` (1: full scale)
    void open_simulated(double tone_hz, double amplitude);
    void close() override;

    // The DDC delivers interleaved float32 I/Q, full scale (an ADC's full-scale tone) at 1
    SampleFormat rx_sample_format() const override { return {SampleKind::Float, 32, 32, false}; }

    // Streaming. The callback runs on the handler's thread; its return value is ignored (stop with stop_rx()).
    void start_rx() override;
    void stop_rx() override;
    bool is_streaming() const override { return streaming_; }
    // The ADC's samples at full scale, which the DDC would hide (here the DDC is the radio's own, in this device)
    // The DDC's filter: a stream running restarts (with a gap) to have it
    void set_rx_filter(double pass, double atten_db) override;
    void set_rx_overload_level(double level) override;
    std::pair<uint64_t, uint64_t> rx_overload(size_t slot = 0) const override;
    // Around a change the stream is restarted for (the sample rate): pause_rx stops a running stream, resume_rx starts
    // it again. What went by in between is put into the queue (resized meanwhile, or not) as lost samples, so readers
    // see a gap. stop_rx in between ends it
    void pause_rx();
    void resume_rx();

    // Tuning. Frequencies are for the active input, chosen from the frequency: HF direct sampling below
    // half the ADC rate, otherwise the VHF/UHF tuner.
    void set_freq(uint64_t freq_hz);
    // Sets the output rate (any, within sample_rate_range: restarting the stream if running); returns it.
    double set_sample_rate(double rate_hz);
    // The lowest and highest output rates (the highest: half the ADC's rate, all of its band). Needs no device
    static std::pair<double, double> sample_rate_range();

    // Gain stages, in dB, snapped to the nearest step of the active input. nullopt: the stage doesn't
    // exist on this model/input. Re-applied when a frequency change switches inputs.
    std::optional<double> set_rx_rf_gain(double gain_db);   // attenuator (HF) / tuner RF gain (VHF)
    std::optional<double> set_rx_if_gain(double gain_db);   // VGA / tuner IF gain

    // The gains a stage ("RF" or "IF") has on the active input [dB]; empty: that input has no such stage
    std::vector<double> rx_gain_steps(const std::string& stage) const;

    void set_bias_t(bool enable);   // on the active input
    // USB transfers in flight in the next stream (of 128 KiB each: 1 ms of the ADC's samples). The libusb handler's; the
    // Windows one has a queue of its own
    void set_transfer(uint32_t count);
    void set_dither(bool enable);
    void set_random(bool enable);
    void set_pga(bool enable);

    std::string name() const;
    uint16_t firmware() const;
    bool is_vhf() const;

protected:
    HardwareError not_open_error() const override;

private:
    friend class ExtIODdc;
    void open_with(std::unique_ptr<fx3class> fx3);
    // The DDC's thread, with `length` I/Q pairs
    void deliver(const float* data, uint32_t length);
    void apply_gains();

    fx3class* fx3_ = nullptr;
    double overload_level_ = 0.98;
    std::unique_ptr<ExtIODdc> ddc_;   // given to the handler, which outlives neither
    double rate_ = 8e6;
    bool streaming_ = false;
    bool rx_paused_ = false;                  // (under life_)
    std::atomic<bool> rx_resuming_{false};    // the next transfer follows a pause: count what went by
    // The streaming thread's; read and set otherwise only while it is stopped
    std::chrono::steady_clock::time_point rx_last_delivery_{};
    std::optional<double> rf_gain_, if_gain_;
};
