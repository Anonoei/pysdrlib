#include "uhd_device.hpp"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <sstream>

#include "hardware_convert.hpp"

namespace {

constexpr size_t TEXT = 4096;   // room for a list or a sensor dump from the shim

std::vector<std::string> lines(const std::string& text) {
    std::vector<std::string> out;
    std::istringstream in(text);
    for (std::string line; std::getline(in, line);)
        if (!line.empty()) out.push_back(line);
    return out;
}

std::map<std::string, std::string> key_values(const std::string& text, char sep) {
    std::map<std::string, std::string> out;
    for (const auto& line : lines(text)) {
        const size_t at = line.find(sep);
        if (at == std::string::npos) continue;
        std::string key = line.substr(0, at), value = line.substr(at + 1);
        const size_t start = value.find_first_not_of(' ');
        out[key] = start == std::string::npos ? "" : value.substr(start);
    }
    return out;
}

const SampleFormat SC16{SampleKind::Int, 16, 16, false};

}  // namespace

void uhd_check(int code, const ushim* s, const char* what) {
    if (code == 0) return;
    std::string message = what;
    if (s && ushim_error(s)[0]) message += std::string(": ") + ushim_error(s);
    throw HardwareError(code, message);
}

std::vector<UHDAddress> uhd_find(const std::string& args) {
    char text[TEXT];
    text[0] = 0;
    const int code = ushim_find(args.c_str(), text, sizeof text);
    if (code) throw HardwareError(code, "uhd_usrp_find failed");
    std::vector<UHDAddress> found;
    for (const auto& line : lines(text)) {   // "type=b200,name=...,serial=...": the shim prints UHD's address strings
        UHDAddress address;
        std::istringstream in(line);
        for (std::string pair; std::getline(in, pair, ',');) {
            const size_t eq = pair.find('=');
            if (eq != std::string::npos) address[pair.substr(0, eq)] = pair.substr(eq + 1);
        }
        found.push_back(address);
    }
    return found;
}

// --- UHDDevice ------------------------------------------------------------- //

UHDDevice::~UHDDevice() {
    try { close(); } catch (...) {}
}

HardwareError UHDDevice::not_open_error() const {
    return HardwareError(UHD_PY_NOT_OPEN, "USRP device is not open");
}

void UHDDevice::open(const std::string& args) {
    close();
    if (uhd_find(args).empty()) throw HardwareError(UHD_PY_NOT_FOUND, "No USRP found" + (args.empty() ? "" : " for '" + args + "'"));
    char err[512] = {0};
    ushim* s = nullptr;
    const int code = ushim_open(args.c_str(), &s, err, sizeof err);
    if (code) throw HardwareError(code, std::string("uhd_usrp_make failed") + (err[0] ? std::string(": ") + err : ""));
    handle_ = s;
}

void UHDDevice::close_handle(ushim* s) { ushim_close(s); }

HardwareError UHDDevice::invalid(const std::string& what) const { return HardwareError(UHD_PY_INVALID, what); }

// ---- receive ---- //

void UHDDevice::check_channels(bool tx, const std::vector<size_t>& channels) const {
    const char* what = tx ? "tx channels" : "rx channels";
    const size_t slots = tx ? MAX_TX_SLOTS : MAX_RX_SLOTS;
    const size_t available = num_channels(tx ? Dir::TX : Dir::RX);
    if (channels.empty() || channels.size() > slots)
        throw invalid(std::string(what) + ": 1-" + std::to_string(slots) + " channels");
    check_listed(channels, available, what);
}

void UHDDevice::open_rx() {
    ushim* s = handle_;
    {
        double r = 0;
        ushim_rate(s, static_cast<int>(Dir::RX), rx_channels_[0], &r);
        rx_rate_ = r;
        rx_clock_moved_ = true;
    }
    size_t max_samps = 0;
    uhd_check(ushim_rx_open(s, rx_channels_.data(), rx_channels_.size(), &max_samps), s, "rx stream");
    // A B2xx's first stream of several channels after one of a single channel, or at another rate than the last of
    // several, can fail to line them up (UHD 4.9 does by itself), and the next is fine: let a short burst, thrown away,
    // be that first one
    if (rx_channels_.size() > 1) {
        if (rx_streamed_ == 1 || (rx_streamed_ > 1 && rx_rate_ != rx_multi_rate_)) rx_prime(max_samps);
        rx_multi_rate_ = rx_rate_;
    }
    rx_streamed_ = rx_channels_.size();
    int code = rx_start_at_ >= 0 ? ushim_rx_start_at(s, rx_start_at_) : ushim_rx_start(s);
    rx_start_at_ = -1;   // (a restart after a pause starts at once)
    if (code) {
        ushim_rx_close(s);
        uhd_check(code, s, "start rx stream");
    }
    rx_max_samps_ = max_samps;
}

void UHDDevice::rx_prime(size_t max_samps) {
    ushim* s = handle_;
    if (ushim_rx_burst(s, max_samps) != 0) return;   // (the start that follows says what is wrong)
    std::vector<std::vector<int16_t>> bufs(rx_channels_.size(), std::vector<int16_t>(2 * max_samps));
    std::vector<void*> ptrs;
    for (auto& b : bufs) ptrs.push_back(b.data());
    // until the radio has been quiet for a moment, whatever it says meanwhile
    const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(1);
    int quiet = 0;
    while (quiet < 3 && std::chrono::steady_clock::now() < until) {
        size_t got = 0;
        const int code = ushim_rx_recv(s, ptrs.data(), max_samps, 0.1, &got);
        quiet = (code == USHIM_RX_TIMEOUT && !got) ? quiet + 1 : 0;
    }
}

void UHDDevice::start_rx_at(double seconds) {
    std::lock_guard<std::recursive_mutex> life(life_);
    require();
    rx_start_at_ = seconds;
    try {
        start_rx();
    } catch (...) {
        rx_start_at_ = -1;
        throw;
    }
    rx_start_at_ = -1;   // (already receiving: nothing was started)
}

void UHDDevice::start_tx_at(double seconds) {
    std::lock_guard<std::recursive_mutex> life(life_);
    require();
    tx_start_at_ = seconds;
    try {
        start_tx();
    } catch (...) {
        tx_start_at_ = -1;
        throw;
    }
    tx_start_at_ = -1;
}

void UHDDevice::pause_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    require();
    if (!is_streaming()) return;
    ThreadedDevice::stop_rx();
    rx_paused_ = true;
}

void UHDDevice::resume_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    require();
    if (!rx_paused_) return;
    rx_paused_ = false;
    rx_resuming_ = true;
    try {
        start_rx();
    } catch (const std::exception& e) {   // the stream is gone: its readers must hear of it
        rx_resuming_ = false;
        set_rx_error(std::string("could not restart the stream: ") + e.what());
        throw;
    }
    // Until the gap is in the queues, so that what the caller does next (a flush, say) comes after it
    const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(1);
    while (rx_resuming_.load() && is_streaming() && std::chrono::steady_clock::now() < until)
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
}

void UHDDevice::stop_rx() {
    std::lock_guard<std::recursive_mutex> life(life_);
    rx_paused_ = false;
    ThreadedDevice::stop_rx();
    rx_resuming_ = false;   // (a resume that saw no packet: the next stream is a new one, with nothing lost before it)
}

// Stop the radio first and let the thread read what is still in flight until the stream goes quiet: packets left
// behind would reach the next stream (UHD's sequence errors, and a radio that stops answering after a clock change)
void UHDDevice::request_rx_stop() { ushim_rx_stop(handle_); }

void UHDDevice::close_rx() { ushim_rx_close(handle_); }

void UHDDevice::rx_loop() {
    ushim* s = handle_;
    const size_t max_samps = rx_max_samps_;
    const size_t n = rx_channels_.size();
    std::vector<std::vector<int16_t>> bufs(n, std::vector<int16_t>(2 * max_samps));
    std::vector<void*> ptrs(n);
    for (size_t k = 0; k < n; k++) ptrs[k] = bufs[k].data();
    // Where the next packet should start (device time): a later one means samples were lost on the way (an overflow).
    // Every channel lost the same ones: their queues skip them, so readers see the gap and the channels stay aligned
    // Times are kept as UHD gives them, whole seconds and a fraction: one double holding a date (Unix or GPS time) is
    // only good to ~2e-7 s, several samples, which would look like losses
    int64_t& next_full = rx_next_full_;
    double& next_frac = rx_next_frac_;
    bool have_time = false;
    bool resuming = rx_resuming_.load();   // after pause_rx
    if (!resuming) rx_next_known_ = false;
    uint64_t stamped = 0;   // the queues the stream was last stamped in (rx_generation)
    auto account = [&](size_t got) {
        int64_t full = 0;
        double frac = 0;
        const double rate = rx_rate_.load();
        if (rx_clock_moved_.exchange(false)) have_time = false;
        const bool timed = ushim_rx_time(s, &full, &frac) == 0;
        const auto now = std::chrono::steady_clock::now();
        if (resuming) {
            // What went by while the stream was paused: lost. The radio's clock says how much, unless the change
            // moved it too (a new master clock), then ours does, roughly
            double away = std::chrono::duration<double>(now - rx_last_delivery_).count() - (rate > 0 ? got / rate : 0);
            if (timed && rx_next_known_) {
                const double clocked = static_cast<double>(full - next_full) + (frac - next_frac);
                if (clocked > 0 && std::abs(clocked - away) < 0.25) away = clocked;
            }
            const size_t lost = static_cast<size_t>(std::max(1.0, away * rate + 0.5));
            for (size_t k = 0; k < n; k++) skip_rx(lost, k);
            rx_lost_ += lost;
            resuming = false;
            rx_resuming_ = false;
            have_time = false;
        }
        rx_last_delivery_ = now;
        if (!timed || rate <= 0) { have_time = false; rx_next_known_ = false; return; }
        const uint64_t generation = rx_generation();   // new queues lost the stamps
        bool restamp = !have_time;
        if (have_time) {
            const double missing = (static_cast<double>(full - next_full) + (frac - next_frac)) * rate;
            if (missing > 0.5 && missing < 60 * rate) {
                const size_t lost = static_cast<size_t>(missing + 0.5);
                for (size_t k = 0; k < n; k++) skip_rx(lost, k);
                rx_lost_ += lost;
            }
            restamp = std::abs(missing) > 0.5;   // the count and the clock parted: readers extrapolate from here
        }
        if (restamp || generation != stamped) {
            for (size_t k = 0; k < n; k++) stamp_rx(static_cast<double>(full) + frac, k);
            stamped = generation;
        }
        const double end = frac + static_cast<double>(got) / rate;
        const double whole = std::floor(end);
        next_full = full + static_cast<int64_t>(whole);
        next_frac = end - whole;
        have_time = true;
        rx_next_known_ = true;
    };
    auto deliver = [&](size_t got) {   // every channel's samples, each to its slot; false: stop
        if (!got) return true;
        account(got);
        for (size_t k = 0; k < n; k++)
            if (dispatch_rx(bufs[k].data(), got * 4, k) != 0) return false;
        return true;
    };
    std::chrono::steady_clock::time_point drain_until{};
    for (;;) {
        if (rx_stop_.load()) {   // draining: read what is in flight, deliver none of it
            const auto now = std::chrono::steady_clock::now();
            if (drain_until == std::chrono::steady_clock::time_point{}) drain_until = now + std::chrono::seconds(1);
            else if (now > drain_until) break;
        }
        size_t got = 0;
        const int code = ushim_rx_recv(s, ptrs.data(), max_samps, 0.1, &got);
        if (rx_stop_.load()) {
            if (code == USHIM_RX_TIMEOUT || (code != 0 && code != USHIM_RX_OVERFLOW)) break;   // quiet: done
            continue;
        }
        if (code == 0) {
            if (!deliver(got)) break;
        } else if (code == USHIM_RX_TIMEOUT) {
            continue;
        } else if (code == USHIM_RX_OVERFLOW) {
            ++rx_overflows_;   // samples were lost between the device and us; the next timestamp says how many
            if (!deliver(got)) break;
        } else {
            std::string why = ushim_error(s);
            if (why.empty()) why = "uhd_rx_streamer_recv failed (error " + std::to_string(code) + ")";
            set_rx_error(why);
            // The radio may be streaming still: stop it and read what is in flight, as `stop_rx` does, or it reaches
            // the next stream (which then fails too)
            ushim_rx_stop(s);
            const auto until = std::chrono::steady_clock::now() + std::chrono::seconds(1);
            while (std::chrono::steady_clock::now() < until) {
                size_t left = 0;
                if (ushim_rx_recv(s, ptrs.data(), max_samps, 0.1, &left) != 0 && !left) break;
            }
            break;
        }
    }
}

// ---- transmit ---- //

void UHDDevice::open_tx() {
    ushim* s = handle_;
    size_t max_samps = 0;
    uhd_check(ushim_tx_open(s, tx_channels_.data(), tx_channels_.size(), &max_samps), s, "tx stream");
    tx_max_samps_ = max_samps;
    tx_first_at_ = tx_start_at_;   // (this call is the start_tx's own: the thread it starts reads it)
}

void UHDDevice::close_tx() { ushim_tx_close(handle_); }

void UHDDevice::tx_loop() {
    ushim* s = handle_;
    const size_t max_samps = tx_max_samps_;
    const size_t nch = tx_channels_.size();
    std::vector<std::vector<hw::cfloat>> in(nch, std::vector<hw::cfloat>(max_samps));
    std::vector<std::vector<int16_t>> out(nch, std::vector<int16_t>(2 * max_samps));
    std::vector<const void*> ptrs(nch);
    for (size_t k = 0; k < nch; k++) ptrs[k] = out[k].data();
    bool first = true;
    // A B210 loses the first 8 ms of what it is given when it has nothing to send (a new stream, or one that ran dry):
    // so much silence goes ahead of the samples then
    constexpr double LEAD_SECONDS = 0.012;
    bool dry = true;
    // A timed start: the first send carries the time, so that the first sample of the burst leaves at it, with the silence
    // that goes ahead of it (if any) at the time before
    double stamp = -1;
    const std::vector<int16_t> zeros(2 * max_samps, 0);
    const std::vector<const void*> silent(nch, zeros.data());
    auto fail = [&](int code) {
        std::string why = ushim_error(s);
        if (why.empty()) why = "uhd_tx_streamer_send failed (error " + std::to_string(code) + ")";
        set_tx_error(why);
    };
    // A send that times out has taken only some of it: send the rest, until it is gone or the stream is stopped
    auto send = [&](const std::vector<const void*>& from, size_t n) {
        size_t done = 0;
        std::vector<const void*> rest(from);
        while (done < n) {
            for (size_t k = 0; k < nch; k++) rest[k] = static_cast<const int16_t*>(from[k]) + 2 * done;
            size_t sent = 0;
            const int code = ushim_tx_send(s, rest.data(), n - done, 0.5, first ? 1 : 0, 0, first ? stamp : -1.0, &sent);
            if (code) { fail(code); return false; }
            if (sent) first = false;
            done += sent;
            if (ushim_tx_async(s) > 0) ++tx_async_errors_;
            if (tx_stop_.load()) break;
        }
        return true;
    };
    auto lead = [&] {
        double rate = 0;
        {
            std::lock_guard<std::mutex> lock(ctl_);
            if (ushim_rate(s, static_cast<int>(Dir::TX), tx_channels_[0], &rate)) return true;
        }
        const size_t lead_samples = static_cast<size_t>(rate * LEAD_SECONDS);
        if (first && tx_first_at_ >= 0) stamp = tx_first_at_ - static_cast<double>(lead_samples) / rate;
        for (size_t left = lead_samples; left && !tx_stop_.load();) {
            const size_t take = std::min(left, max_samps);
            if (!send(silent, take)) return false;
            left -= take;
        }
        return true;
    };
    while (!tx_stop_.load()) {
        bool idle = false;
        const size_t n = gather_tx(in, !first, &idle);
        if (n == 0) continue;
        for (size_t k = 0; k < nch; k++)
            hw::encode_samples(SC16, in[k].data(), n, reinterpret_cast<unsigned char*>(out[k].data()));
        if (dry && !idle && !lead()) break;
        dry = idle;
        if (first && stamp < 0 && tx_first_at_ >= 0) stamp = tx_first_at_;
        if (!send(ptrs, n)) break;
    }
    if (!first) {   // end the burst
        size_t sent = 0;
        ushim_tx_send(s, ptrs.data(), 0, 0.1, 0, 1, -1.0, &sent);
    }
}

// ---- controls ---- //

#define CTL() std::lock_guard<std::mutex> lock_(ctl_); ushim* s = require()
#define DIR(d) static_cast<int>(d)

void UHDDevice::set_rate(Dir d, double rate, size_t chan) {
    CTL();
    uhd_check(ushim_set_rate(s, DIR(d), rate, chan), s, "set rate");
    if (d == Dir::RX && !rx_channels_.empty() && chan == rx_channels_[0]) {
        double r = 0;
        if (ushim_rate(s, DIR(d), chan, &r) == 0) rx_rate_ = r;
        rx_clock_moved_ = true;
    }
}
double UHDDevice::rate(Dir d, size_t chan) const { CTL(); double v = 0; uhd_check(ushim_rate(s, DIR(d), chan, &v), s, "get rate"); return v; }
std::vector<std::vector<double>> UHDDevice::rate_ranges(Dir d, size_t chan) const {
    CTL();
    double flat[3 * 32];
    size_t n = 0;
    uhd_check(ushim_rate_ranges(s, DIR(d), chan, flat, 32, &n), s, "get rates");
    std::vector<std::vector<double>> out;
    for (size_t i = 0; i < n; i++) out.push_back({flat[3 * i], flat[3 * i + 1], flat[3 * i + 2]});
    return out;
}
void UHDDevice::set_freq(Dir d, double freq, size_t chan) { CTL(); uhd_check(ushim_set_freq(s, DIR(d), freq, chan), s, "set freq"); }
double UHDDevice::freq(Dir d, size_t chan) const { CTL(); double v = 0; uhd_check(ushim_freq(s, DIR(d), chan, &v), s, "get freq"); return v; }
std::pair<double, double> UHDDevice::freq_range(Dir d, size_t chan) const {
    CTL();
    double lo = 0, hi = 0;
    uhd_check(ushim_freq_range(s, DIR(d), chan, &lo, &hi), s, "get freq range");
    return {lo, hi};
}
void UHDDevice::set_gain(Dir d, double gain, size_t chan) { CTL(); uhd_check(ushim_set_gain(s, DIR(d), gain, chan), s, "set gain"); }
double UHDDevice::gain(Dir d, size_t chan) const { CTL(); double v = 0; uhd_check(ushim_gain(s, DIR(d), chan, &v), s, "get gain"); return v; }
std::vector<double> UHDDevice::gain_range(Dir d, size_t chan) const {
    CTL();
    double lo = 0, hi = 0, step = 0;
    uhd_check(ushim_gain_range(s, DIR(d), chan, &lo, &hi, &step), s, "get gain range");
    return {lo, hi, step};
}
void UHDDevice::set_agc(bool enable, size_t chan) { CTL(); uhd_check(ushim_set_agc(s, enable, chan), s, "set agc"); }
void UHDDevice::set_bandwidth(Dir d, double bw, size_t chan) { CTL(); uhd_check(ushim_set_bandwidth(s, DIR(d), bw, chan), s, "set bandwidth"); }
double UHDDevice::bandwidth(Dir d, size_t chan) const { CTL(); double v = 0; uhd_check(ushim_bandwidth(s, DIR(d), chan, &v), s, "get bandwidth"); return v; }
std::pair<double, double> UHDDevice::bandwidth_range(Dir d, size_t chan) const {
    CTL();
    double lo = 0, hi = 0;
    uhd_check(ushim_bandwidth_range(s, DIR(d), chan, &lo, &hi), s, "get bandwidth range");
    return {lo, hi};
}
void UHDDevice::set_antenna(Dir d, const std::string& name, size_t chan) { CTL(); uhd_check(ushim_set_antenna(s, DIR(d), name.c_str(), chan), s, "set antenna"); }
std::string UHDDevice::antenna(Dir d, size_t chan) const {
    CTL();
    char text[256] = {0};
    uhd_check(ushim_antenna(s, DIR(d), chan, text, sizeof text), s, "get antenna");
    return text;
}
std::vector<std::string> UHDDevice::antennas(Dir d, size_t chan) const {
    CTL();
    char text[TEXT] = {0};
    uhd_check(ushim_antennas(s, DIR(d), chan, text, sizeof text), s, "get antennas");
    return lines(text);
}
void UHDDevice::set_dc_offset(bool enable, size_t chan) { CTL(); uhd_check(ushim_set_dc_offset(s, enable, chan), s, "set dc offset"); }
void UHDDevice::set_iq_balance(bool enable, size_t chan) { CTL(); uhd_check(ushim_set_iq_balance(s, enable, chan), s, "set iq balance"); }
size_t UHDDevice::num_channels(Dir d) const { CTL(); size_t n = 0; uhd_check(ushim_num_channels(s, DIR(d), &n), s, "get channels"); return n; }
std::map<std::string, std::string> UHDDevice::sensors(Dir d, size_t chan) const {
    CTL();
    char text[TEXT] = {0};
    uhd_check(ushim_channel_sensors(s, DIR(d), chan, text, sizeof text), s, "get sensors");
    return key_values(text, '=');
}

void UHDDevice::set_master_clock_rate(double rate) { CTL(); uhd_check(ushim_set_master_clock_rate(s, rate), s, "set master clock rate"); rx_clock_moved_ = true; }
double UHDDevice::master_clock_rate() const { CTL(); double v = 0; uhd_check(ushim_master_clock_rate(s, &v), s, "get master clock rate"); return v; }
void UHDDevice::set_clock_source(const std::string& name) { CTL(); uhd_check(ushim_set_clock_source(s, name.c_str()), s, "set clock source"); }
std::string UHDDevice::clock_source() const { CTL(); char t[256] = {0}; uhd_check(ushim_clock_source(s, t, sizeof t), s, "get clock source"); return t; }
std::vector<std::string> UHDDevice::clock_sources() const { CTL(); char t[TEXT] = {0}; uhd_check(ushim_clock_sources(s, t, sizeof t), s, "get clock sources"); return lines(t); }
void UHDDevice::set_time_source(const std::string& name) { CTL(); uhd_check(ushim_set_time_source(s, name.c_str()), s, "set time source"); }
std::string UHDDevice::time_source() const { CTL(); char t[256] = {0}; uhd_check(ushim_time_source(s, t, sizeof t), s, "get time source"); return t; }
std::vector<std::string> UHDDevice::time_sources() const { CTL(); char t[TEXT] = {0}; uhd_check(ushim_time_sources(s, t, sizeof t), s, "get time sources"); return lines(t); }
double UHDDevice::time_now() const { CTL(); double v = 0; uhd_check(ushim_time_now(s, &v), s, "get time"); return v; }
void UHDDevice::set_time_now(double seconds) { CTL(); uhd_check(ushim_set_time_now(s, seconds), s, "set time"); rx_clock_moved_ = true; }
void UHDDevice::set_time_next_pps(double seconds) { CTL(); uhd_check(ushim_set_time_next_pps(s, seconds), s, "set time at pps"); rx_clock_moved_ = true; }
std::map<std::string, std::string> UHDDevice::mboard_sensors() const {
    CTL();
    char text[TEXT] = {0};
    uhd_check(ushim_mboard_sensors(s, text, sizeof text), s, "get mboard sensors");
    return key_values(text, '=');
}

std::map<std::string, std::string> UHDDevice::info() const {
    CTL();
    char text[TEXT] = {0};
    uhd_check(ushim_info(s, text, sizeof text), s, "get info");
    return key_values(text, '=');
}
