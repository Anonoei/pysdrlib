#include "hackrf_device.hpp"

#include "hardware_convert.hpp"

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <mutex>

namespace {
// Guards libhackrf's global state: its one libusb context, its count of open devices (not atomic) and ours of lists
std::mutex g_usb_mutex;
bool g_initialized = false;
int g_lists = 0;   // device lists alive: each holds devices of the context

void init_locked() {
    if (g_initialized) return;
    hackrf_check(hackrf_init(), "hackrf_init");
    g_initialized = true;
}

// libhackrf keeps the libusb context hackrf_init() makes, and a context only learns of radios that come or go afterwards
// from udev events. Where those don't arrive (an unprivileged container) a radio that reconnected could not be opened, so
// look with a new context whenever nothing is using the old one (hackrf_exit refuses while a device is open).
void refresh_locked() {
    if (g_initialized && g_lists == 0 && hackrf_exit() == HACKRF_SUCCESS) g_initialized = false;
    init_locked();
}
}

void hackrf_init_checked() {
    std::lock_guard<std::mutex> lock(g_usb_mutex);
    init_locked();
}

void hackrf_exit_checked() {
    std::lock_guard<std::mutex> lock(g_usb_mutex);
    if (!g_initialized) return;
    g_initialized = false;
    hackrf_check(hackrf_exit(), "hackrf_exit");
}

void hackrf_check(int result, const char* what) {
    if (result >= 0) return;
    const char* name = hackrf_error_name(static_cast<enum hackrf_error>(result));
    throw HardwareError(result, std::string(what) + ": " + (name ? name : "unknown error"));
}

// --- HackRFDevice ---------------------------------------------------------- //

HackRFDevice::~HackRFDevice() {
    try { close(); } catch (...) {}
}

HardwareError HackRFDevice::not_open_error() const {
    return HardwareError(HACKRF_PY_NOT_OPEN, "HackRF device is not open");
}

void HackRFDevice::open() {
    std::lock_guard<std::recursive_mutex> life(life_);
    close();
    std::lock_guard<std::mutex> usb(g_usb_mutex);
    refresh_locked();
    hackrf_check(hackrf_open(&handle_), "hackrf_open");
}

void HackRFDevice::open_by_serial(const std::string& serial) {
    std::lock_guard<std::recursive_mutex> life(life_);
    close();
    std::lock_guard<std::mutex> usb(g_usb_mutex);
    refresh_locked();
    hackrf_check(hackrf_open_by_serial(serial.c_str(), &handle_), "hackrf_open_by_serial");
}

void HackRFDevice::open_from_list(hackrf_device_list_t* list, int index) {
    std::lock_guard<std::recursive_mutex> life(life_);
    close();
    std::lock_guard<std::mutex> usb(g_usb_mutex);
    hackrf_check(hackrf_device_list_open(list, index, &handle_), "hackrf_device_list_open");
}

void HackRFDevice::close() {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (!handle_) return;
    hackrf_device* h = handle_;
    handle_ = nullptr;
    tx_[0].close();                    // wake blocked writers; the callback then sends silence
    tx_active_ = false;
    std::lock_guard<std::mutex> usb(g_usb_mutex);
    int result = hackrf_close(h);   // joins the streaming thread
    hackrf_check(result, "hackrf_close");
}

int HackRFDevice::rx_trampoline(hackrf_transfer* transfer) {
    auto* self = static_cast<HackRFDevice*>(transfer->rx_ctx);
    if (!self) return -1;
    return self->dispatch_rx(transfer->buffer, static_cast<size_t>(transfer->valid_length));
}

void HackRFDevice::set_transfer(uint32_t count, uint32_t bytes) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_transfer_queue(require(), count, bytes), "hackrf_set_transfer_queue");
}

void HackRFDevice::start_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (tx_active_.load()) throw HardwareError(HACKRF_ERROR_BUSY, "HackRF is transmitting (half-duplex): stop_tx() first");
    hackrf_check(hackrf_start_rx(require(), &HackRFDevice::rx_trampoline, this), "hackrf_start_rx");
}

void HackRFDevice::stop_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_stop_rx(require()), "hackrf_stop_rx");
}

int HackRFDevice::tx_trampoline(hackrf_transfer* transfer) {
    auto* self = static_cast<HackRFDevice*>(transfer->tx_ctx);
    if (!self) return -1;
    const size_t capacity = static_cast<size_t>(transfer->buffer_length) / 2;   // complex samples that fit
    const size_t want = std::min(capacity, self->tx_scratch_.size());
    const size_t got = want ? self->tx_[0].read(self->tx_scratch_.data(), want, 0.0) : 0;
    if (got) hw::encode_samples({SampleKind::Int, 8, 8, false}, self->tx_scratch_.data(), got, transfer->buffer);
    if (got < capacity) {   // nothing (or not enough) queued: fill the rest with silence rather than stall
        std::memset(transfer->buffer + 2 * got, 0, 2 * (capacity - got));
        self->tx_[0].note_underrun(capacity - got);
    }
    transfer->valid_length = transfer->buffer_length;
    return 0;
}

void HackRFDevice::start_tx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_device* h = require();
    if (tx_active_.load()) return;
    if (tx_[0].capacity() == 0) throw HardwareError(HACKRF_ERROR_INVALID_PARAM, "set_tx_buffer() before start_tx()");
    if (is_streaming()) throw HardwareError(HACKRF_ERROR_BUSY, "HackRF is receiving (half-duplex): stop_rx() first");
    tx_scratch_.assign(hackrf_get_transfer_buffer_size(h) / 2, hw::cfloat(0.f, 0.f));
    tx_[0].open();
    tx_active_ = true;
    int r = hackrf_start_tx(h, &HackRFDevice::tx_trampoline, this);
    if (r < 0) {
        tx_active_ = false;
        tx_[0].close();
        hackrf_check(r, "hackrf_start_tx");
    }
}

void HackRFDevice::stop_tx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_device* h = require();
    if (!tx_active_.load()) return;
    tx_[0].close();   // wakes writers blocked on a full queue
    tx_active_ = false;
    hackrf_check(hackrf_stop_tx(h), "hackrf_stop_tx");
}

// libhackrf just stops calling the transmit callback when the stream dies (a transfer fails, the radio is unplugged)
bool HackRFDevice::tx_died() const {
    std::unique_lock<std::recursive_mutex> life(life_, std::try_to_lock);   // busy: stopping or closing closes the queue
    return life && handle_ && tx_active_.load() && hackrf_is_streaming(handle_) != HACKRF_TRUE;
}

std::string HackRFDevice::tx_error() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (!tx_active_.load() || !handle_) return "";
    const int r = hackrf_is_streaming(handle_);
    if (r == HACKRF_TRUE) return "";
    const char* name = hackrf_error_name(static_cast<enum hackrf_error>(r));
    return std::string("transmit stream ended: ") + (name ? name : "unknown error");
}

bool HackRFDevice::is_streaming() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    if (!handle_) return false;
    int r = hackrf_is_streaming(handle_);
    if (r == HACKRF_TRUE) return true;
    // A stream that ended (stop_rx, or the callback returned non-zero) is "not streaming", not a failure.
    if (r == HACKRF_ERROR_STREAMING_STOPPED || r == HACKRF_ERROR_STREAMING_EXIT_CALLED) return false;
    hackrf_check(r, "hackrf_is_streaming");
    return false;
}

void HackRFDevice::set_freq(uint64_t freq_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_freq(require(), freq_hz), "hackrf_set_freq");
}
void HackRFDevice::set_sample_rate(double sample_rate_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_sample_rate(require(), sample_rate_hz), "hackrf_set_sample_rate");
}
void HackRFDevice::set_baseband_filter_bandwidth(uint32_t bandwidth_hz) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_baseband_filter_bandwidth(require(), bandwidth_hz), "hackrf_set_baseband_filter_bandwidth");
}
void HackRFDevice::set_hw_sync_mode(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_hw_sync_mode(require(), enable ? 1 : 0), "hackrf_set_hw_sync_mode");
}

void HackRFDevice::set_rx_rf_gain(bool amp_enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_amp_enable(require(), amp_enable ? 1 : 0), "hackrf_set_amp_enable");
}
void HackRFDevice::set_rx_if_gain(uint32_t gain) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_lna_gain(require(), gain), "hackrf_set_lna_gain");
}
void HackRFDevice::set_rx_bb_gain(uint32_t gain) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_vga_gain(require(), gain), "hackrf_set_vga_gain");
}
void HackRFDevice::set_tx_rf_gain(bool amp_enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_amp_enable(require(), amp_enable ? 1 : 0), "hackrf_set_amp_enable");
}
void HackRFDevice::set_tx_if_gain(uint32_t gain) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_txvga_gain(require(), gain), "hackrf_set_txvga_gain");
}
void HackRFDevice::set_antenna_enable(bool enable) {
    std::lock_guard<std::recursive_mutex> life(life_);
    hackrf_check(hackrf_set_antenna_enable(require(), enable ? 1 : 0), "hackrf_set_antenna_enable");
}

uint8_t HackRFDevice::board_id_read() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    uint8_t id = 0;
    hackrf_check(hackrf_board_id_read(require(), &id), "hackrf_board_id_read");
    return id;
}

std::string HackRFDevice::version_string_read() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    char version[256] = {0};
    hackrf_check(hackrf_version_string_read(require(), version, 255), "hackrf_version_string_read");
    return version;
}

std::string HackRFDevice::usb_api_version_read() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    uint16_t v = 0;
    hackrf_check(hackrf_usb_api_version_read(require(), &v), "hackrf_usb_api_version_read");
    char buf[16];
    std::snprintf(buf, sizeof buf, "%x.%02x", (v >> 8) & 0xFF, v & 0xFF);
    return buf;
}

std::pair<std::string, std::string> HackRFDevice::board_partid_serialno_read() const {
    std::lock_guard<std::recursive_mutex> life(life_);
    read_partid_serialno_t p{};
    hackrf_check(hackrf_board_partid_serialno_read(require(), &p), "hackrf_board_partid_serialno_read");
    char part[32], serial[40];
    std::snprintf(part, sizeof part, "0x%08x 0x%08x", p.part_id[0], p.part_id[1]);
    std::snprintf(serial, sizeof serial, "%08x%08x%08x%08x",
                  p.serial_no[0], p.serial_no[1], p.serial_no[2], p.serial_no[3]);
    return {part, serial};
}

// --- HackRFDeviceList ------------------------------------------------------ //

HackRFDeviceList::HackRFDeviceList() {
    std::lock_guard<std::mutex> usb(g_usb_mutex);
    refresh_locked();
    list_ = hackrf_device_list();
    if (list_) ++g_lists;
}
HackRFDeviceList::~HackRFDeviceList() { close(); }

void HackRFDeviceList::close() {
    std::lock_guard<std::mutex> usb(g_usb_mutex);
    if (list_) {
        --g_lists;
        hackrf_device_list_free(list_);
        list_ = nullptr;
    }
}

int HackRFDeviceList::device_count() const { return list_ ? list_->devicecount : 0; }

std::vector<std::string> HackRFDeviceList::serial_numbers() const {
    std::vector<std::string> out;
    for (int i = 0; i < device_count(); ++i)
        out.emplace_back(list_->serial_numbers[i] ? list_->serial_numbers[i] : "");
    return out;
}

std::vector<int> HackRFDeviceList::usb_board_ids() const {
    std::vector<int> out;
    for (int i = 0; i < device_count(); ++i)
        out.push_back(static_cast<int>(list_->usb_board_ids[i]));
    return out;
}
