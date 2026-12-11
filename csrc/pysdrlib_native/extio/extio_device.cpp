#include "extio_device.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <memory>
#include <thread>
#include <vector>

#include "dsp/ddc.hpp"
#include "r2iq.h"

// In the library (usb_guard.cpp): Windows can't import its global variables as they are declared
extern "C" void pysdrlib_adc_clock(uint32_t* adc_rate, uint32_t* bandswitch);

namespace {

constexpr double MIN_RATE = 10e3;   // (lower takes the DDC's second stage longer to fill than a read waits)

double adc_rate() {
    uint32_t adc, bandswitch;
    pysdrlib_adc_clock(&adc, &bandswitch);
    return adc;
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

// pysdrlib's DDC for the handler: each block of ADC samples it takes off USB (`input`) -> float, with the ADC's randomizer
// undone when it is on -> hw::dsp::Ddc -> the device's receive queue, on a thread of its own. Upstream's DDC wrote into
// `output` for the handler's thread to pass on, through a mixer for what its bins left of the shift; this one passes it on
// itself, and its tuning is exact, so the handler's thread waits on an `output` nothing fills (TurnOff releases it).
class ExtIODdc : public r2iqControlClass {
public:
    explicit ExtIODdc(ExtIODevice* device) : device_(device) {}
    ~ExtIODdc() override { TurnOff(); }

    void Init(float, ringbuffer<int16_t>* input, ringbuffer<float>* output) override {
        input_ = input;
        output_ = output;
    }

    // The output rate, for the next TurnOn
    void set_rate(double rate) { rate_ = rate; }

    // The ADC's samples at full scale, before the DDC (see hw::dsp::Overload)
    hw::dsp::Overload overload;

    // The handler tunes with the input frequency to shift to 0 Hz, relative to half the ADC's rate. On VHF the tuner's
    // IF arrives mirrored (the handler sets the sideband): the band at minus that frequency is the right way round
    float setFreqOffset(float offset) override {
        offset_ = offset;
        return 0.0f;   // (nothing is left for the handler's mixer)
    }

    void TurnOn() override {
        TurnOff();
        const hw::RxDdcSpec& filter = device_->rx_filter();
        ddc_ = std::make_unique<hw::dsp::Ddc>(adc_rate(), rate_, true, filter.pass, filter.atten_db);
        input_->Start();
        output_->Start();
        r2iqOn = true;
        thread_ = std::thread([this] { run(); });
    }

    // Stops, and lets go of the handler's rings: call before the handler is destroyed (they are its members)
    void release() {
        TurnOff();
        input_ = nullptr;
        output_ = nullptr;
    }

    void TurnOff() override {
        r2iqOn = false;
        if (input_) input_->Stop();
        if (output_) output_->Stop();
        if (thread_.joinable()) thread_.join();
    }

private:
    void run() {
        std::vector<float> adc;
        std::vector<hw::dsp::cfloat> out;
        const double half = ddc_->in_rate() / 2;
        while (r2iqOn) {
            const int16_t* block = input_->getReadPtr();
            if (!r2iqOn) break;
            const size_t n = static_cast<size_t>(input_->getBlockSize());
            adc.resize(n);
            constexpr float scale = 1.0f / 32768;
            if (getRand()) {   // the randomizer XORs each sample's other bits with its lowest
                for (size_t i = 0; i < n; i++) {
                    const int16_t v = block[i];
                    adc[i] = static_cast<float>((v & 1) ? static_cast<int16_t>(v ^ -2) : v) * scale;
                }
            } else {
                for (size_t i = 0; i < n; i++) adc[i] = static_cast<float>(block[i]) * scale;
            }
            input_->ReadDone();
            overload.count_real(adc.data(), n);
            const double shift = double(offset_.load()) * half * (getSideband() ? -1 : 1);
            if (shift != ddc_->shift()) ddc_->set_shift(shift);
            out.clear();
            ddc_->process(adc.data(), n, out);
            if (!out.empty()) device_->deliver(reinterpret_cast<const float*>(out.data()), static_cast<uint32_t>(out.size()));
        }
    }

    ExtIODevice* device_;
    ringbuffer<int16_t>* input_ = nullptr;
    ringbuffer<float>* output_ = nullptr;
    std::unique_ptr<hw::dsp::Ddc> ddc_;
    std::thread thread_;
    double rate_ = 8e6;
    std::atomic<float> offset_{0.0f};
};

namespace {
// The handler's own delivery, of what its DDC writes to `output`: this one writes none
void never_called(void*, const float*, uint32_t) {}

// An RX888 mkII for tests (`open_simulated`): accepts every command, and streams a tone at `tone_hz` (as the ADC sees it:
// the antenna's frequency on HF, the tuner's IF on VHF) of `amplitude` (1: the ADC's full scale), at the ADC's pace
class SimulatedFx3 : public fx3class {
public:
    SimulatedFx3(double tone_hz, double amplitude) : tone_(tone_hz), amplitude_(amplitude) {}
    ~SimulatedFx3() override { StopStream(); }
    bool Open() override { return true; }
    bool Control(FX3Command, uint8_t) override { return true; }
    bool Control(FX3Command, uint32_t) override { return true; }
    bool Control(FX3Command, uint64_t) override { return true; }
    bool SetArgument(uint16_t, uint16_t) override { return true; }
    bool GetHardwareInfo(uint32_t* data) override {
        const uint8_t info[4] = {RX888r2, 0x02, 0x01, 0};   // the model, then the firmware's version
        std::memcpy(data, info, sizeof(info));
        return true;
    }
    bool ReadDebugTrace(uint8_t*, uint8_t) override { return true; }
    bool Enumerate(unsigned char&, char*) override { return false; }
    void StartStream(ringbuffer<int16_t>& input, int) override {
        StopStream();
        input.setBlockSize(transferSamples);
        run_ = true;
        thread_ = std::thread([this, &input] {
            const double adc = adc_rate(), step = 2 * 3.14159265358979323846 * tone_ / adc;
            const auto block = std::chrono::duration<double>(transferSamples / adc);
            auto next = std::chrono::steady_clock::now();
            while (run_) {
                int16_t* out = input.getWritePtr();
                if (!run_) break;
                for (uint32_t i = 0; i < transferSamples; i++, n_++)
                    out[i] = static_cast<int16_t>(std::lrint(amplitude_ * 32767 * std::cos(step * double(n_ % uint64_t(adc)))));
                input.WriteDone();
                next += std::chrono::duration_cast<std::chrono::steady_clock::duration>(block);
                std::this_thread::sleep_until(next);
            }
        });
    }
    void StopStream() override {
        run_ = false;
        if (thread_.joinable()) thread_.join();
    }

private:
    double tone_, amplitude_;
    uint64_t n_ = 0;
    std::atomic<bool> run_{false};
    std::thread thread_;
};
}  // namespace

ExtIODevice::ExtIODevice() = default;

ExtIODevice::~ExtIODevice() {
    try { close(); } catch (...) {}
}

HardwareError ExtIODevice::not_open_error() const {
    return HardwareError(EXTIO_ERROR_NOT_OPEN, "RX888 device is not open");
}

void ExtIODevice::open() {
    std::unique_ptr<fx3class> fx3(CreateUsbHandler());
    if (!fx3 || !fx3->Open()) throw HardwareError(EXTIO_ERROR_NOT_FOUND, "No SDDC device found");
    open_with(std::move(fx3));
}

void ExtIODevice::open_simulated(double tone_hz, double amplitude) {
    open_with(std::make_unique<SimulatedFx3>(tone_hz, amplitude));
}

void ExtIODevice::open_with(std::unique_ptr<fx3class> fx3) {
    std::lock_guard<std::recursive_mutex> life(life_);
    close();

    auto ddc = std::make_unique<ExtIODdc>(this);
    auto handler = std::make_unique<RadioHandlerClass>();
    handler->Init(fx3.get(), &never_called, ddc.get(), this);
    if (handler->getModel() == NORADIO) {
        handler->Close();   // before fx3: the hardware powers itself down through it
        ddc->release();     // (the handler goes first, and the rings with it)
        throw HardwareError(EXTIO_ERROR_NOT_FOUND, "Connected SDDC device is not a supported radio");
    }

    fx3_ = fx3.release();
    ddc_ = std::move(ddc);
    ddc_->set_rate(rate_);
    ddc_->overload.set_level(overload_level_);
    handle_ = handler.release();
}

void ExtIODevice::close() {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (!handle_) return;
    RadioHandlerClass* handler = handle_;
    handle_ = nullptr;
    handler->Stop();    // joins the streaming threads, so nothing can call dispatch_rx after this
    handler->Close();   // powers the hardware down; needs fx3_ still alive
    ddc_->release();
    delete handler;
    ddc_.reset();
    delete fx3_;
    fx3_ = nullptr;
    streaming_ = false;
    rx_paused_ = false;
    rx_resuming_ = false;
    rf_gain_.reset();
    if_gain_.reset();
}

void ExtIODevice::deliver(const float* data, uint32_t length) {
    const size_t bytes = static_cast<size_t>(length) * 2 * sizeof(float);   // `length` counts I/Q pairs
    const auto now = std::chrono::steady_clock::now();
    if (rx_resuming_.load()) {   // after pause_rx: what went by, less what this transfer holds, is lost
        const double away = std::chrono::duration<double>(now - rx_last_delivery_).count() - length / rate_;
        skip_rx(static_cast<size_t>(std::max(1.0, away * rate_ + 0.5)));
        rx_resuming_ = false;
    }
    rx_last_delivery_ = now;
    dispatch_rx(data, bytes);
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
    h->Start(0);   // (the index of a rate upstream's DDC would take: ExtIODdc has its own)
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
    h->Start(0);
    streaming_ = true;
    // Until the gap is in the queue, so that what the caller does next (a flush, say) comes after it
    const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(1);
    while (rx_resuming_.load() && std::chrono::steady_clock::now() < until)
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
}

void ExtIODevice::set_freq(uint64_t freq_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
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
    // (NaN gets through the clamp below, and a DDC that won't be made for it leaves the handler half started)
    if (!std::isfinite(rate_hz)) throw HardwareError(EXTIO_ERROR_INVALID_PARAM, "the sample rate must be a number");
    const auto [lo, hi] = sample_rate_range();
    const double rate = std::min(std::max(rate_hz, lo), hi);   // (the DDC makes any)
    const bool changed = rate != rate_;
    if (changed && streaming_) h->Stop();   // (the DDC is made for a rate when the stream starts)
    rate_ = rate;
    ddc_->set_rate(rate_);
    if (changed && streaming_) h->Start(0);
    return rate;
}

std::pair<double, double> ExtIODevice::sample_rate_range() { return {MIN_RATE, adc_rate() / 2}; }

void ExtIODevice::set_rx_filter(double pass, double atten_db) {
    std::lock_guard<std::recursive_mutex> life(life_);
    HardwareDevice<RadioHandlerClass*>::set_rx_filter(pass, atten_db);
    if (streaming_) {
        pause_rx();
        resume_rx();
    }
}
void ExtIODevice::set_rx_overload_level(double level) {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (ddc_) ddc_->overload.set_level(level);
    overload_level_ = level;
}
std::pair<uint64_t, uint64_t> ExtIODevice::rx_overload(size_t) const {
    std::lock_guard<std::recursive_mutex> life(life_);
    return ddc_ ? ddc_->overload.counts() : std::pair<uint64_t, uint64_t>{0, 0};
}

std::optional<double> ExtIODevice::set_rx_rf_gain(double gain_db) {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    rf_gain_ = gain_db;
    const int index = nearest_step(*h, &RadioHandlerClass::GetRFAttSteps, gain_db);
    if (index < 0) return std::nullopt;
    h->UpdateattRF(index);
    return step_value(*h, &RadioHandlerClass::GetRFAttSteps, index);
}

std::optional<double> ExtIODevice::set_rx_if_gain(double gain_db) {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    if_gain_ = gain_db;
    const int index = nearest_step(*h, &RadioHandlerClass::GetIFGainSteps, gain_db);
    if (index < 0) return std::nullopt;
    h->UpdateIFGain(index);
    return step_value(*h, &RadioHandlerClass::GetIFGainSteps, index);
}

std::vector<double> ExtIODevice::rx_gain_steps(const std::string& stage) const {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    const float* steps = nullptr;
    const int count = stage == "RF" ? h->GetRFAttSteps(&steps) : h->GetIFGainSteps(&steps);
    return count > 0 ? std::vector<double>(steps, steps + count) : std::vector<double>();
}

// Switching inputs resets the radio's gain stages; restore what was asked for
void ExtIODevice::apply_gains() {
    if (rf_gain_) set_rx_rf_gain(*rf_gain_);
    if (if_gain_) set_rx_if_gain(*if_gain_);
}

void ExtIODevice::set_transfer(uint32_t count) {
    if (count < 2 || count > 256) throw HardwareError(EXTIO_ERROR_INVALID_PARAM, "2 to 256 USB transfers can be in flight");
    sddc_set_concurrent_transfers(count);   // (read when the vendor library's stream opens)
}

void ExtIODevice::set_bias_t(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    RadioHandlerClass* h = require();
    if (h->GetmodeRF() == VHFMODE) h->UpdBiasT_VHF(enable);
    else h->UpdBiasT_HF(enable);
}

void ExtIODevice::set_dither(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    require()->UptDither(enable);
}
void ExtIODevice::set_random(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    require()->UptRand(enable);
}
void ExtIODevice::set_pga(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    require()->UptPga(enable);
}

std::string ExtIODevice::name() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    return require()->getName();
}
uint16_t ExtIODevice::firmware() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    return require()->GetFirmware();
}
bool ExtIODevice::is_vhf() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    return require()->GetmodeRF() == VHFMODE;
}
