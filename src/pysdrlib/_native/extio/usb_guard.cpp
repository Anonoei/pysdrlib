// Works around upstream bugs in Core's Linux FX3 handler, most of which would crash or hang the interpreter. CMakeLists.txt compiles upstream's definitions as real_*, so callers get these.
//
//  - It never initializes `devidx`, only fx3handler::Enumerate() does and that dereferences a null
//    list when the device can't be opened. Only one device is supported, so always open the first.
//  - When the open fails (no device, or no permission) it still sends the device a command, through
//    a null handle. Make that a failed command, so Open() just returns false.
//  - Its USB event thread calls libusb_handle_events_completed(), which can block for up to 60 s when no
//    transfer is pending (as after the stream died and every transfer timed out). stop_rx()/close() join that
//    thread, so they hung that long, and with them whatever called them. Wait in short slices instead.
//  - streaming_stop() (streaming.c) waits for every bulk transfer in flight to finish BEFORE cancelling them, so on a
//    radio that sends nothing each runs out its 5 s timeout first. Cancel first, then wait for them to come back.
//    streaming_close() frees transfers whether or not they came back: one still in flight is left alone (leaked).
//    Both also dereference a stream that failed to open (null).
//  - Stopping the FX3 (STOPFX3) on a radio that no longer answers took the 5 s every command may: give it 0.5 s.
//  - usb_device_open() uploads the firmware to a radio in its bootloader (as after power-on), then looks for the radio
//    that comes back with the libusb context it made before. Where udev events don't reach libusb (an unprivileged
//    container) that context never learns of it, and the first open failed. Open again: a new context looks afresh.
//
// The streaming wrappers mirror `struct streaming`, which is private to streaming.c. It is from the snapshot named in
// src/pysdrlib/extio/vendor/PROVENANCE: when bumping ExtIO_sddc, check that struct is still laid out as below.
#include <chrono>
#include <cstdio>
#include <thread>
#ifdef _MSC_VER
#include <intrin.h>
#endif

#include "ExtIO_sddc/Core/arch/linux/usb_device.h"
#include "ExtIO_sddc/Core/arch/linux/usb_device_internals.h"

// Core's ADC clock settings, for the extension (extio_device.cpp)
extern uint32_t adcnominalfreq, N2_BANDSWITCH;
extern "C" void pysdrlib_adc_clock(uint32_t *adc_rate, uint32_t *bandswitch) {
    *adc_rate = adcnominalfreq;
    *bandswitch = N2_BANDSWITCH;
}

namespace {

// ExtIO_sddc/Interface.h's FX3Command values the guards care about
constexpr uint8_t STOPFX3 = 0xAB;
constexpr unsigned SHORT_COMMAND_MS = 500;
constexpr auto STOP_DRAIN = std::chrono::milliseconds(1000);   // cancelled transfers come back in well under this

// usb_device.c's ids of an FX3 in its bootloader and running the firmware
constexpr uint16_t FX3_VENDOR = 0x04b4, FX3_BOOTLOADER = 0x00f3, FX3_STREAMER = 0x00f1;
constexpr int REAPPEAR_POLLS = 30;   // of 100 ms, on top of upstream's 500 ms, for the firmware to come back

// streaming.c's `enum StreamingStatus` and `struct streaming` (see above)
enum MirrorStatus { STATUS_OFF, STATUS_READY, STATUS_STREAMING, STATUS_CANCELLED, STATUS_FAILED = 0xff };
struct streaming_mirror {
    MirrorStatus status;
    int random;
    usb_device_t *usb_device;
    uint32_t sample_rate;
    uint32_t frame_size;
    uint32_t num_frames;
    void (*callback)(uint32_t, uint8_t *, void *);
    void *callback_context;
    uint8_t **frames;
    struct libusb_transfer **transfers;
    int active_transfers;   // C11 atomic_int: same size and alignment as int; only accessed atomically
};

int active(const streaming_mirror *s) {
#ifdef _MSC_VER
    return _InterlockedOr(reinterpret_cast<volatile long *>(const_cast<int *>(&s->active_transfers)), 0);
#else
    return __atomic_load_n(&s->active_transfers, __ATOMIC_SEQ_CST);
#endif
}

// Looks with a context of its own, so it sees what is attached now
bool attached(uint16_t product) {
    libusb_context *ctx = nullptr;
    if (libusb_init(&ctx) < 0) return false;
    libusb_device **list = nullptr;
    const ssize_t n = libusb_get_device_list(ctx, &list);
    bool found = false;
    for (ssize_t i = 0; i < n && !found; ++i) {
        libusb_device_descriptor desc;
        found = libusb_get_device_descriptor(list[i], &desc) == 0 && desc.idVendor == FX3_VENDOR && desc.idProduct == product;
    }
    if (n >= 0) libusb_free_device_list(list, 1);
    libusb_exit(ctx);
    return found;
}

}  // namespace

extern "C" {

usb_device_t *real_usb_device_open(int index, const char *image, uint32_t size);
int real_usb_device_control(usb_device_t *t, uint8_t request, uint16_t value,
                            uint16_t index, uint8_t *data, uint16_t length, int read);
int real_streaming_stop(void *s);
void real_streaming_close(void *s);

#ifdef _WIN32
int LIBUSB_CALL guarded_kernel_driver_active(libusb_device_handle *handle, int interface_number) {
    const int ret = libusb_kernel_driver_active(handle, interface_number);
    return ret == LIBUSB_ERROR_NOT_SUPPORTED ? 0 : ret;
}
#endif

usb_device_t *usb_device_open(int, const char *image, uint32_t size) {
    const bool booting = attached(FX3_BOOTLOADER);
    usb_device_t *t = real_usb_device_open(0, image, size);
    if (t != nullptr || !booting) return t;
    for (int i = 0; i < REAPPEAR_POLLS && !attached(FX3_STREAMER); ++i) {
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
    return real_usb_device_open(0, image, size);
}

int usb_device_control(usb_device_t *t, uint8_t request, uint16_t value,
                              uint16_t index, uint8_t *data, uint16_t length, int read) {
    if (t == nullptr) return -1;
    if (request == STOPFX3 && !read) {
        const uint8_t type = LIBUSB_ENDPOINT_OUT | LIBUSB_REQUEST_TYPE_VENDOR | LIBUSB_RECIPIENT_DEVICE;
        return libusb_control_transfer(t->dev_handle, type, request, value, index, data, length, SHORT_COMMAND_MS) < 0 ? -1 : 0;
    }
    return real_usb_device_control(t, request, value, index, data, length, read);
}

int usb_device_handle_events(usb_device_t *t) {
    struct timeval slice = {0, 100000};
    return libusb_handle_events_timeout_completed(t->context, &slice, &t->completed);
}

int streaming_stop(void *stream) {
    auto *s = static_cast<streaming_mirror *>(stream);
    if (s == nullptr) return -1;
    if (s->callback == nullptr) return real_streaming_stop(stream);   // synchronous: nothing in flight
    s->status = STATUS_CANCELLED;   // the callback stops resubmitting
    for (uint32_t i = 0; i < s->num_frames; ++i) {
        libusb_cancel_transfer(s->transfers[i]);   // LIBUSB_ERROR_NOT_FOUND: already back
    }
    // Callers have joined the event thread: deliver the cancellations here
    const auto deadline = std::chrono::steady_clock::now() + STOP_DRAIN;
    while (active(s) > 0 && std::chrono::steady_clock::now() < deadline) {
        struct timeval slice = {0, 10000};
        libusb_handle_events_timeout_completed(s->usb_device->context, &slice, nullptr);
    }
    if (active(s) > 0) {
        fprintf(stderr, "ERROR - %d USB transfers did not come back after being cancelled\n", active(s));
        s->status = STATUS_FAILED;
    }
    return 0;
}

void streaming_close(void *stream) {
    auto *s = static_cast<streaming_mirror *>(stream);
    if (s == nullptr) return;
    if (s->callback != nullptr && active(s) > 0) return;   // libusb still owns a transfer: freeing it would corrupt memory
    real_streaming_close(stream);
}

}
