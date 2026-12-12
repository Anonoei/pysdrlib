// A stand-in for csrc/pysdrlib_native/uhd/uhd_shim.c, so the real uhd_device.cpp and uhd_pybind.cpp run without UHD or a radio (see
// test_uhd_native.py). The radio is lossless, and its clock is exact. FAKE_RXFAIL / FAKE_TXFAIL: the receive / transmit
// calls that work before one fails. FAKE_TXPART: a send takes only this many samples, as one that timed out does. As a
// B2xx does, the first stream of several channels after one of a single channel fails to line them up, as does one
// whose rate changes while it runs; and two channels can't be streamed with a master clock over 30.72 MHz
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <thread>

#include "uhd_shim.h"

struct ushim {
    double rate[2] = {10e6, 10e6}, clock = 40e6;
    std::atomic<bool> streaming{false};
    std::atomic<int> in_control{0};
    int64_t base_full = 0, last_full = 0;
    double base_frac = 0, last_frac = 0;
    unsigned long long samples = 0;   // since the base time
    int rx_calls = 0, tx_calls = 0;
    size_t rx_channels = 0;   // of the last receive stream
    bool unaligned = false, burst = false;
    double multi_rate = 0;   // of the last stream of several channels
    long long tx_samples = 0, tx_wrong = 0;
    double tx_first_at = -1;   // the time the first send was given (negative: none)
    long long tx_timed_sends = 0;
};

static long setting(const char* name) { const char* v = std::getenv(name); return v ? std::atol(v) : 0; }
static void nap(double s) { std::this_thread::sleep_for(std::chrono::duration<double>(s)); }
static void at(const ushim* s, double rate, int64_t* full, double* frac) {   // the clock, `samples` after the base
    const double since = s->base_frac + s->samples / rate, whole = std::floor(since);
    *full = s->base_full + static_cast<int64_t>(whole);
    *frac = since - whole;
}
static int text(char* out, size_t cap, const char* value) { std::snprintf(out, cap, "%s", value); return 0; }

extern "C" {
int ushim_find(const char*, char* out, size_t cap) { return text(out, cap, "type=fake,serial=1"); }
int ushim_open(const char*, ushim** out, char*, size_t) { *out = new ushim; return 0; }
void ushim_close(ushim* s) {   // (leaked on purpose, so a use after this is reported and not a crash)
    if (s->in_control) std::fprintf(stderr, "USE-AFTER-FREE\n");
}
const char* ushim_error(const ushim*) { return "fake USB error"; }
int ushim_info(ushim*, char* o, size_t c) { return text(o, c, "mboard_id=fake"); }
int ushim_mboard_name(ushim*, char* o, size_t c) { return text(o, c, "fake"); }
int ushim_set_master_clock_rate(ushim* s, double r) { s->clock = r; return 0; }
int ushim_master_clock_rate(ushim* s, double* r) { *r = s->clock; return 0; }
int ushim_set_clock_source(ushim*, const char*) { return 0; }
int ushim_clock_source(ushim*, char* o, size_t c) { return text(o, c, "internal"); }
int ushim_clock_sources(ushim*, char* o, size_t c) { return text(o, c, "internal"); }
int ushim_set_time_source(ushim*, const char*) { return 0; }
int ushim_time_source(ushim*, char* o, size_t c) { return text(o, c, "none"); }
int ushim_time_sources(ushim*, char* o, size_t c) { return text(o, c, "none"); }
int ushim_time_now(ushim* s, double* t) { *t = static_cast<double>(s->base_full); return 0; }
int ushim_set_time_now(ushim* s, double t) {
    s->base_full = static_cast<int64_t>(t);
    s->base_frac = t - static_cast<double>(s->base_full);
    s->samples = 0;
    return 0;
}
int ushim_set_time_next_pps(ushim* s, double t) { return ushim_set_time_now(s, t); }
int ushim_mboard_sensors(ushim* s, char* o, size_t c) {   // slow, as a real one can be
    ++s->in_control;
    nap(0.3);
    --s->in_control;
    return text(o, c, "a=1");
}
int ushim_num_channels(ushim*, int, size_t* n) { *n = 2; return 0; }
int ushim_set_rate(ushim* s, int dir, double r, size_t) {
    if (dir == 0 && r != s->rate[0]) {   // the clock runs on across the change
        int64_t full;
        double frac;
        at(s, s->rate[0], &full, &frac);
        s->base_full = full;
        s->base_frac = frac;
        s->samples = 0;
    }
    if (dir == 0 && s->streaming && s->rx_channels > 1 && r != s->rate[0]) s->unaligned = true;
    s->rate[dir] = r;
    nap(0.003);   // the stream runs on meanwhile
    return 0;
}
int ushim_rate(ushim* s, int dir, size_t, double* r) { *r = s->rate[dir]; return 0; }
int ushim_rate_ranges(ushim*, int, size_t, double*, size_t, size_t* n) { *n = 0; return 0; }
int ushim_set_freq(ushim*, int, double, size_t) { return 0; }
int ushim_freq(ushim*, int, size_t, double* f) { *f = 1e9; return 0; }
int ushim_freq_range(ushim*, int, size_t, double* lo, double* hi) { *lo = 5e7; *hi = 6e9; return 0; }
int ushim_set_gain(ushim*, int, double, size_t) { return 0; }
int ushim_gain(ushim*, int, size_t, double* g) { *g = 0; return 0; }
int ushim_gain_range(ushim*, int, size_t, double* lo, double* hi, double* step) { *lo = 0; *hi = 76; *step = 1; return 0; }
int ushim_set_agc(ushim*, int, size_t) { return 0; }
int ushim_set_bandwidth(ushim*, int, double, size_t) { return 0; }
int ushim_bandwidth(ushim*, int, size_t, double* b) { *b = 1e6; return 0; }
int ushim_bandwidth_range(ushim*, int, size_t, double* lo, double* hi) { *lo = 2e5; *hi = 56e6; return 0; }
int ushim_set_antenna(ushim*, int, const char*, size_t) { return 0; }
int ushim_antenna(ushim*, int, size_t, char* o, size_t c) { return text(o, c, "RX2"); }
int ushim_antennas(ushim*, int, size_t, char* o, size_t c) { return text(o, c, "RX2"); }
int ushim_set_dc_offset(ushim*, int, size_t) { return 0; }
int ushim_set_iq_balance(ushim*, int, size_t) { return 0; }
int ushim_channel_sensors(ushim*, int, size_t, char* o, size_t c) { return text(o, c, "a=1"); }
int ushim_rx_open(ushim* s, const size_t*, size_t n, size_t* max) {
    if (n > 1 && s->clock > 30.72e6 + 1) return 4;
    if (s->rx_channels == 1 && n > 1) s->unaligned = true;
    if (n > 1) {
        if (s->multi_rate && s->multi_rate != s->rate[0]) s->unaligned = true;
        s->multi_rate = s->rate[0];
    }
    s->rx_channels = n;
    *max = 2000;
    return 0;
}
void ushim_rx_close(ushim*) {}
int ushim_rx_start(ushim* s) { s->burst = false; s->streaming = true; return 0; }
int ushim_rx_start_at(ushim* s, double t) { ushim_set_time_now(s, t); return ushim_rx_start(s); }
int ushim_rx_burst(ushim* s, size_t) { s->burst = true; s->streaming = true; return 0; }
int ushim_rx_stop(ushim* s) { s->streaming = false; return 0; }
int ushim_rx_recv(ushim* s, void**, size_t max, double timeout, size_t* got) {
    *got = 0;
    if (!s->streaming) { nap(timeout); return USHIM_RX_TIMEOUT; }
    nap(std::max(0.0002, max / s->rate[0]));   // (a packet takes as long as the rate says: a reader that keeps up with the rate keeps up here)
    if (s->burst) s->streaming = false;   // one packet, and done
    if (s->unaligned) {
        if (s->burst) s->unaligned = false;
        return USHIM_RX_OTHER;
    }
    if (s->burst) return 0;
    if (setting("FAKE_RXFAIL") && ++s->rx_calls > setting("FAKE_RXFAIL")) return USHIM_RX_OTHER;
    at(s, s->rate[0], &s->last_full, &s->last_frac);
    s->samples += max;
    *got = max;
    return 0;
}
int ushim_rx_time(ushim* s, int64_t* full, double* frac) { *full = s->last_full; *frac = s->last_frac; return 0; }
int ushim_tx_open(ushim*, const size_t*, size_t, size_t* max) { *max = 2000; return 0; }
void ushim_tx_close(ushim* s) {   // what arrived: the test sends I = 1 + sample number % 999
    if (s->tx_samples) std::fprintf(stderr, "TX samples=%lld wrong=%lld\n", s->tx_samples, s->tx_wrong);
    if (s->tx_first_at >= 0 || s->tx_timed_sends) std::fprintf(stderr, "TX first_at=%.6f timed_sends=%lld\n", s->tx_first_at, s->tx_timed_sends);
    s->tx_samples = s->tx_wrong = 0;
    s->tx_first_at = -1;
    s->tx_timed_sends = 0;
}
int ushim_tx_send(ushim* s, const void** bufs, size_t n, double, int, int, double at, size_t* sent) {
    nap(0.001);
    if (at >= 0) {
        if (!s->tx_timed_sends++) s->tx_first_at = at;
    }
    if (setting("FAKE_TXFAIL") && ++s->tx_calls > setting("FAKE_TXFAIL")) return 21;
    const size_t part = static_cast<size_t>(setting("FAKE_TXPART"));
    *sent = part && part < n ? part : n;
    const int16_t* iq = static_cast<const int16_t*>(bufs[0]);
    for (size_t i = 0; i < *sent; i++)
        if (iq[2 * i]) {   // zeros are the silence sent when there is nothing queued
            if (iq[2 * i] != 1 + s->tx_samples % 999) ++s->tx_wrong;
            ++s->tx_samples;
        }
    return 0;
}
int ushim_tx_async(ushim*) { return 0; }
}
