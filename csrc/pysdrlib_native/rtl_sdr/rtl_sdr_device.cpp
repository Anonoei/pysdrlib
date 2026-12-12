#include "rtl_sdr_device.hpp"

#include "rtl_tuners.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <limits>

void rtlsdr_check(int result, const char* what) {
    if (result >= 0) return;
    throw HardwareError(RTLSDR_ERROR_FAILED, std::string(what) + " failed (" + std::to_string(result) + ")");
}

// While samples stream, the first demodulator register write after a pause can stall (LIBUSB_ERROR_PIPE, -9) on some
// hosts and the next one goes through (an RTL-SDR Blog V4 in an LXC container, 2026-12-08: librtlsdr alone did it,
// every time, after ~1 s of streaming). librtlsdr doesn't report every write that fails: rtlsdr_set_sample_rate drops
// the tuner's filter setting without a word, which leaves the narrow filter of a low rate on a high one. So a write
// that changes nothing goes first and takes the stall (the demodulator's AGC off, as it always is here), and a setter
// that still reports one (all are safe to repeat) is retried
namespace {
constexpr int USB_PIPE_STALL = -9;
// The control endpoint stalls its first transfer after it has been idle (measured on a V4: every call 0.3 s or more
// after the last, never one 50 ms after), and the transfer lost can be one of a tuner call's own. A harmless one goes
// first to take it (two control transfers, 8 ms) unless the endpoint was just used
constexpr int64_t STALL_IDLE_NS = 50'000'000;
int64_t now_ns() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}
template <class F> int past_stall(rtlsdr_dev_t* dev, std::atomic<int64_t>& last, F call) {
    if (now_ns() - last.load() > STALL_IDLE_NS)
        rtlsdr_set_agc_mode(dev, 0);
    int result = call();
    if (result == USB_PIPE_STALL) result = call();
    last = now_ns();
    return result;
}

// librtlsdr's own transfers are 256 KiB, 55 ms at 2.4 MS/s, and a change takes two of them to show: a stream asks for
// ones of `transfer_seconds_` (set_transfer; the package's settings.py says how long and how many, and why), of the
// sizes librtlsdr takes
constexpr uint32_t TRANSFER_STEP = 512, TRANSFER_LEAST = 2048, TRANSFER_MOST = 262144;   // bytes
uint32_t transfer_bytes(uint32_t rate, double seconds) {
    auto bytes = static_cast<uint32_t>(rate * 2.0 * seconds);
    return std::clamp((bytes + TRANSFER_STEP - 1) / TRANSFER_STEP * TRANSFER_STEP, TRANSFER_LEAST, TRANSFER_MOST);
}
}

uint32_t rtlsdr_device_count() { return rtlsdr_get_device_count(); }

std::tuple<std::string, std::string, std::string, std::string> rtlsdr_device_info(uint32_t index) {
    if (index >= rtlsdr_get_device_count())
        throw HardwareError(RTLSDR_ERROR_NOT_FOUND, "No RTL-SDR with index " + std::to_string(index));
    char manufacturer[256] = {0}, product[256] = {0}, serial[256] = {0};
    rtlsdr_get_device_usb_strings(index, manufacturer, product, serial);   // fails for unreadable dongles: left empty
    const char* name = rtlsdr_get_device_name(index);
    return {name ? name : "", manufacturer, product, serial};
}

// --- RTLSDRDevice ---------------------------------------------------------- //

RTLSDRDevice::~RTLSDRDevice() {
    try { close(); } catch (...) {}
}

HardwareError RTLSDRDevice::not_open_error() const {
    return HardwareError(RTLSDR_ERROR_NOT_OPEN, "RTL-SDR device is not open");
}

void RTLSDRDevice::open(uint32_t index) {
    std::lock_guard<std::recursive_mutex> life(life_);
    close();
    if (index >= rtlsdr_get_device_count())
        throw HardwareError(RTLSDR_ERROR_NOT_FOUND, "No RTL-SDR with index " + std::to_string(index));
    rtlsdr_dev_t* dev = nullptr;
    if (rtlsdr_open(&dev, index) < 0 || !dev)
        throw HardwareError(RTLSDR_ERROR_OPEN_FAILED,
                            "rtlsdr_open failed: no permission to use the USB device (check your udev rules), "
                            "or something else is using it");
    handle_ = dev;
    manual_ = false;
}

void RTLSDRDevice::open_by_serial(const std::string& serial) {
    int index = rtlsdr_get_index_by_serial(serial.c_str());
    if (index < 0)
        throw HardwareError(RTLSDR_ERROR_NOT_FOUND, "No RTL-SDR with serial number '" + serial + "'");
    open(static_cast<uint32_t>(index));
}

void RTLSDRDevice::close() {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (!handle_) return;
    stop_stream();                  // joins the streaming thread
    rtlsdr_dev_t* h = handle_;
    handle_ = nullptr;
    rtlsdr_set_agc_mode(h, 0);   // (a stall here, or the tuner's standby command is the one lost: see past_stall)
    rtlsdr_check(rtlsdr_close(h), "rtlsdr_close");
}

void RTLSDRDevice::rx_trampoline(unsigned char* buf, uint32_t len, void* ctx) {
    auto* self = static_cast<RTLSDRDevice*>(ctx);
    if (self->dispatch_rx(buf, len) != 0 && self->handle_)
        rtlsdr_cancel_async(self->handle_);   // the callback asked to stop
}

void RTLSDRDevice::start_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    std::lock_guard<std::mutex> lock(stream_mutex_);
    if (running_)
        throw HardwareError(RTLSDR_ERROR_BUSY, "RTL-SDR is already streaming");
    if (reader_.joinable()) reader_.join();   // a stream that ended by itself
    rtlsdr_check(rtlsdr_reset_buffer(dev), "rtlsdr_reset_buffer");
    rtlsdr_set_keep_i2c_repeater(dev, 1);   // (pysdrlib's librtlsdr: a retune is then 11 control transfers, not 15)
    running_ = true;
    uint32_t length = transfer_bytes(rtlsdr_get_sample_rate(dev), transfer_seconds_), count = transfers_;
    transfer_samples_ = length / 2;
    reader_ = std::thread([this, dev, length, count] {
        rtlsdr_read_async(dev, &RTLSDRDevice::rx_trampoline, this, count, length);   // blocks until cancelled
        running_ = false;
    });
}

void RTLSDRDevice::set_transfer(double seconds, uint32_t count) {
    if (!(seconds > 0) || count < 2)
        throw HardwareError(RTLSDR_ERROR_INVALID_PARAM, "a transfer takes a positive time, and at least two are needed");
    std::lock_guard<std::mutex> lock(stream_mutex_);
    transfer_seconds_ = seconds;
    transfers_ = count;
}

void RTLSDRDevice::stop_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    require();
    stop_stream();
}

void RTLSDRDevice::stop_stream() {
    std::lock_guard<std::mutex> lock(stream_mutex_);
    if (!reader_.joinable()) return;
    if (reader_.get_id() == std::this_thread::get_id())
        throw HardwareError(RTLSDR_ERROR_BUSY, "stop_rx cannot be called from the receive callback; return non-zero instead");
    // The cancel is ignored until the reader has entered rtlsdr_read_async, so repeat it until it ends
    while (running_) {
        rtlsdr_cancel_async(handle_);
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    reader_.join();
    if (handle_) rtlsdr_set_keep_i2c_repeater(handle_, 0);
}

void RTLSDRDevice::set_freq(uint64_t freq_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    if (freq_hz > std::numeric_limits<uint32_t>::max())
        throw HardwareError(RTLSDR_ERROR_INVALID_PARAM, "frequency is out of range for RTL-SDR");
    rtlsdr_check(past_stall(dev, last_control_, [&] { return rtlsdr_set_center_freq(dev, static_cast<uint32_t>(freq_hz)); }),
                 "rtlsdr_set_center_freq");
}

double RTLSDRDevice::set_sample_rate(double rate_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    int result = past_stall(dev, last_control_, [&] { return rtlsdr_set_sample_rate(dev, static_cast<uint32_t>(std::llround(rate_hz))); });
    if (result == -EINVAL)
        throw HardwareError(RTLSDR_ERROR_INVALID_PARAM,
                            "RTL-SDR sample rate must be 225,001-300,000 or 900,001-3,200,000 Hz");
    rtlsdr_check(result, "rtlsdr_set_sample_rate");
    return static_cast<double>(rtlsdr_get_sample_rate(dev));
}

void RTLSDRDevice::set_freq_correction(int ppm) {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    int result = past_stall(dev, last_control_, [&] { return rtlsdr_set_freq_correction(dev, ppm); });
    if (result == -2) return;   // already set to this
    rtlsdr_check(result, "rtlsdr_set_freq_correction");
}

std::vector<double> RTLSDRDevice::gains() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    int count = rtlsdr_get_tuner_gains(dev, nullptr);
    rtlsdr_check(count, "rtlsdr_get_tuner_gains");
    std::vector<int> tenths(count);
    if (count) rtlsdr_check(rtlsdr_get_tuner_gains(dev, tenths.data()), "rtlsdr_get_tuner_gains");
    std::vector<double> out;
    for (int t : tenths) out.push_back(t / 10.0);
    return out;
}

double RTLSDRDevice::set_rx_rf_gain(double gain_db) {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    std::vector<double> steps = gains();
    if (steps.empty())
        throw HardwareError(RTLSDR_ERROR_FAILED, "this tuner has no adjustable gain");
    double nearest = *std::min_element(steps.begin(), steps.end(), [&](double a, double b) {
        return std::fabs(a - gain_db) < std::fabs(b - gain_db);
    });
    if (!manual_) {   // (a control transfer takes ms: only when it changes anything)
        rtlsdr_check(past_stall(dev, last_control_, [&] { return rtlsdr_set_tuner_gain_mode(dev, 1); }), "rtlsdr_set_tuner_gain_mode");
        manual_ = true;
    }
    int tenths = static_cast<int>(std::lround(nearest * 10));
    rtlsdr_check(past_stall(dev, last_control_, [&] { return rtlsdr_set_tuner_gain(dev, tenths); }), "rtlsdr_set_tuner_gain");
    return nearest;
}

void RTLSDRDevice::set_agc(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    manual_ = false;   // (until it is known to have worked)
    rtlsdr_check(past_stall(dev, last_control_, [&] { return rtlsdr_set_tuner_gain_mode(dev, enable ? 0 : 1); }), "rtlsdr_set_tuner_gain_mode");
    manual_ = !enable;
}

void RTLSDRDevice::set_bias_t(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    rtlsdr_dev_t* dev = require();
    rtlsdr_check(past_stall(dev, last_control_, [&] { return rtlsdr_set_bias_tee(dev, enable ? 1 : 0); }), "rtlsdr_set_bias_tee");
}

std::string RTLSDRDevice::tuner() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    const char* name = rtl::tuner_name(rtlsdr_get_tuner_type(require()));
    return name ? name : "unknown";
}

std::tuple<std::string, std::string, std::string> RTLSDRDevice::usb_strings() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    char manufacturer[256] = {0}, product[256] = {0}, serial[256] = {0};
    rtlsdr_check(rtlsdr_get_usb_strings(require(), manufacturer, product, serial), "rtlsdr_get_usb_strings");
    return {manufacturer, product, serial};
}
