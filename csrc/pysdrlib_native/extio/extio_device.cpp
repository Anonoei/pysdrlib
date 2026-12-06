#include "extio_device.hpp"

#include <algorithm>
#include <cmath>
#include <memory>
#include <thread>

// In the library (usb_guard.cpp): Windows can't import its global variables as they are declared
extern "C" void pysdrlib_adc_clock(uint32_t* adc_rate, uint32_t* bandswitch);

namespace {

// Supported sample rates are the ADC rate decimated by powers of two (the index Start() takes):
// 0..4 -> 2, 4, 8, 16, 32 MHz at 64 MHz, plus one more octave when the ADC runs above the band switch.
int rate_count() {
    uint32_t adc, bandswitch;
    pysdrlib_adc_clock(&adc, &bandswitch);
    return adc > bandswitch ? 6 : 5;
}

double rate_at(int index) {
    uint32_t adc, bandswitch;
    pysdrlib_adc_clock(&adc, &bandswitch);
    double base = adc / 64.0;
    if (adc > bandswitch) base /= 2;
    return base * 2.0 * (1 << index);
}

using StepsFn = int (RadioHandlerClass::*)(const float**) const;

// Index of the step closest to `gain_db`, or -1 if there are no steps
int nearest_step(const RadioHandlerClass& h, StepsFn steps_of, double gain_db) {
    const float* steps = nullptr;
    const int count = (h.*steps_of)(&steps);
    int best = -1;
    for (int i = 0; i < count; i++) {
        if (best < 0 || std::abs(steps[i] - gain_db) < std::abs(steps[best] - gain_db)) best = i;
    }
    return best;
}

float step_value(const RadioHandlerClass& h, StepsFn steps_of, int index) {
    const float* steps = nullptr;
    (h.*steps_of)(&steps);
    return steps[index];
}

}  // namespace

ExtIODevice::~ExtIODevice() {
    try { close(); } catch (...) {}
}

HardwareError ExtIODevice::not_open_error() const {
    return HardwareError(EXTIO_ERROR_NOT_OPEN, "RX888 device is not open");
}

void ExtIODevice::open() {
    std::lock_guard<std::recursive_mutex> life(life_);
    close();

    std::unique_ptr<fx3class> fx3(CreateUsbHandler());
    if (!fx3 || !fx3->Open()) throw HardwareError(EXTIO_ERROR_NOT_FOUND, "No SDDC device found");

    auto handler = std::make_unique<RadioHandlerClass>();
    handler->Init(fx3.get(), &ExtIODevice::rx_trampoline, nullptr, this);
    if (handler->getModel() == NORADIO) {
        handler->Close();   // before fx3: the hardware powers itself down through it
        throw HardwareError(EXTIO_ERROR_NOT_FOUND, "Connected SDDC device is not a supported radio");
    }

    fx3_ = fx3.release();
    handle_ = handler.release();
    rate_index_ = 0;
}

void ExtIODevice::close() {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (!handle_) return;
    RadioHandlerClass* handler = handle_;
    handle_ = nullptr;
    handler->Stop();    // joins the streaming threads, so nothing can call dispatch_rx after this
    handler->Close();   // powers the hardware down; needs fx3_ still alive
    delete handler;
    delete fx3_;
    fx3_ = nullptr;
    streaming_ = false;
    rx_paused_ = false;
    rx_resuming_ = false;
    rf_gain_.reset();
    if_gain_.reset();
}

void ExtIODevice::rx_trampoline(void* context, const float* data, uint32_t length) {
    const size_t bytes = static_cast<size_t>(length) * 2 * sizeof(float);   // `length` counts I/Q pairs
    ExtIODevice* self = static_cast<ExtIODevice*>(context);
    const auto now = std::chrono::steady_clock::now();
    if (self->rx_resuming_.load()) {   // after pause_rx: what went by, less what this transfer holds, is lost
        const double rate = rate_at(self->rate_index_);
        const double away = std::chrono::duration<double>(now - self->rx_last_delivery_).count() - length / rate;
        self->skip_rx(static_cast<size_t>(std::max(1.0, away * rate + 0.5)));
        self->rx_resuming_ = false;
    }
    self->rx_last_delivery_ = now;
    self->dispatch_rx(data, bytes);
}

void ExtIODevice::start_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    // Until the first tuning picks an input (HF or VHF), the ADC is idle: the stream would start and deliver nothing
    if (h->GetmodeRF() == NOMODE) throw HardwareError(EXTIO_ERROR_INVALID_PARAM, "Tune the RX888 (set_freq) before start_rx");
    h->Stop();   // (Start would too, but nothing may deliver while these are set)
    rx_paused_ = false;
    rx_resuming_ = false;
    rx_last_delivery_ = std::chrono::steady_clock::now();
    h->Start(rate_index_);
    streaming_ = true;
}

void ExtIODevice::stop_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    require()->Stop();
    streaming_ = false;
    rx_paused_ = false;
    rx_resuming_ = false;
}

void ExtIODevice::pause_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    if (!streaming_) return;
    h->Stop();
    streaming_ = false;
    rx_paused_ = true;
}

void ExtIODevice::resume_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    if (!rx_paused_) return;
    rx_paused_ = false;
    rx_resuming_ = true;
    h->Start(rate_index_);
    streaming_ = true;
    // Until the gap is in the queue, so that what the caller does next (a flush, say) comes after it
    const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(1);
    while (rx_resuming_.load() && std::chrono::steady_clock::now() < until)
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
}

void ExtIODevice::set_freq(uint64_t freq_hz) {
    RadioHandlerClass* h = require();
    const rf_mode mode = h->PrepareLo(freq_hz);
    if (mode == NOMODE) throw HardwareError(EXTIO_ERROR_INVALID_PARAM, "Frequency is outside the device's range");
    if (mode != h->GetmodeRF()) {
        h->UpdatemodeRF(mode);
        apply_gains();
    }
    h->TuneLO(freq_hz);
}

double ExtIODevice::set_sample_rate(double rate_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    int best = 0;
    for (int i = 1; i < rate_count(); i++) {
        if (std::abs(rate_at(i) - rate_hz) < std::abs(rate_at(best) - rate_hz)) best = i;
    }
    const bool changed = best != rate_index_;
    if (changed && streaming_) h->Stop();   // (the streaming thread reads rate_index_)
    rate_index_ = best;
    if (changed && streaming_) h->Start(rate_index_);
    return rate_at(best);
}

std::vector<double> ExtIODevice::sample_rates() const {
    std::vector<double> rates;
    for (int i = 0; i < rate_count(); i++) rates.push_back(rate_at(i));
    return rates;
}

std::optional<double> ExtIODevice::set_rx_rf_gain(double gain_db) {
    RadioHandlerClass* h = require();
    rf_gain_ = gain_db;
    const int index = nearest_step(*h, &RadioHandlerClass::GetRFAttSteps, gain_db);
    if (index < 0) return std::nullopt;
    h->UpdateattRF(index);
    return step_value(*h, &RadioHandlerClass::GetRFAttSteps, index);
}

std::optional<double> ExtIODevice::set_rx_if_gain(double gain_db) {
    RadioHandlerClass* h = require();
    if_gain_ = gain_db;
    const int index = nearest_step(*h, &RadioHandlerClass::GetIFGainSteps, gain_db);
    if (index < 0) return std::nullopt;
    h->UpdateIFGain(index);
    return step_value(*h, &RadioHandlerClass::GetIFGainSteps, index);
}

// Switching inputs resets the radio's gain stages; restore what was asked for
void ExtIODevice::apply_gains() {
    if (rf_gain_) set_rx_rf_gain(*rf_gain_);
    if (if_gain_) set_rx_if_gain(*if_gain_);
}

void ExtIODevice::set_bias_t(bool enable) {
    RadioHandlerClass* h = require();
    if (h->GetmodeRF() == VHFMODE) h->UpdBiasT_VHF(enable);
    else h->UpdBiasT_HF(enable);
}

void ExtIODevice::set_dither(bool enable) { require()->UptDither(enable); }
void ExtIODevice::set_random(bool enable) { require()->UptRand(enable); }
void ExtIODevice::set_pga(bool enable) { require()->UptPga(enable); }

std::string ExtIODevice::name() const { return require()->getName(); }
uint16_t ExtIODevice::firmware() const { return require()->GetFirmware(); }
bool ExtIODevice::is_vhf() const { return require()->GetmodeRF() == VHFMODE; }
