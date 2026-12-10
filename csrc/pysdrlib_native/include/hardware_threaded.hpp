#pragma once

// A HardwareDevice for a vendor library that is polled rather than calls back: pysdrlib runs the receive and transmit
// threads itself, over several channels each way. Here is what such drivers share: starting and stopping the threads,
// the choice of channels, close(), the errors the threads end on, and the transmit thread's wait for every channel's
// samples. A driver supplies the hooks: the vendor calls, and the loops.

#include <algorithm>
#include <atomic>
#include <chrono>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "hardware_wrapper.hpp"

template <typename HandleT>
class ThreadedDevice : public HardwareDevice<HandleT> {
    using Base = HardwareDevice<HandleT>;

public:
    // Receive: the stream carries `rx_channels` (default channel 0); channel k of the list goes to queue slot k
    // (set_rx_buffer(samples, slots) first). All of them are sampled together: their indices line up
    void set_rx_channels(const std::vector<size_t>& channels) {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        check_channels(false, channels);
        if (rx_running_.load()) throw invalid("stop_rx() before changing the rx channels");
        rx_channels_ = channels;
    }
    std::vector<size_t> rx_channels() const { return rx_channels_; }
    // Transmit: write complex64 per channel slot, the transmit thread encodes it. Several channels go out sample
    // for sample together: the thread sends only what every channel's queue has (silence for all when none has any)
    void set_tx_channels(const std::vector<size_t>& channels) {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        check_channels(true, channels);
        if (tx_running_.load()) throw invalid("stop_tx() before changing the tx channels");
        tx_channels_ = channels;
    }
    std::vector<size_t> tx_channels() const { return tx_channels_; }

    void start_rx() override {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        this->require();
        if (rx_running_.load()) return;
        if (rx_thread_.joinable()) rx_thread_.join();   // a thread that stopped itself on an error
        if (this->rx_slots() < rx_channels_.size()) throw invalid("set_rx_buffer(samples, slots) needs a slot for each rx channel");
        open_rx();
        {
            std::lock_guard<std::mutex> lock(err_m_);
            rx_error_.clear();
        }
        rx_stop_ = false;
        rx_running_ = true;
        rx_thread_ = std::thread([this] {
            rx_loop();
            rx_running_ = false;
        });
    }

    void stop_rx() override {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        this->require();   // a closed device is an error, like the other drivers'
        if (!rx_thread_.joinable() && !rx_running_.load()) return;
        request_rx_stop();
        rx_stop_ = true;
        if (rx_thread_.joinable()) rx_thread_.join();
        rx_running_ = false;
        close_rx();
    }

    void start_tx() override {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        this->require();
        if (tx_running_.load()) return;
        if (tx_thread_.joinable()) tx_thread_.join();
        if (this->tx_[0].capacity() == 0) throw invalid("set_tx_buffer() before start_tx()");
        open_tx();
        {
            std::lock_guard<std::mutex> lock(err_m_);
            tx_error_.clear();
        }
        for (size_t k = 0; k < tx_channels_.size(); k++) this->tx_[k].open();
        tx_stop_ = false;
        tx_running_ = true;
        tx_thread_ = std::thread([this] {
            tx_loop();
            for (auto& q : this->tx_) q.close();   // nothing reads them now: a writer waiting for room must not wait on
            tx_running_ = false;
        });
    }

    void stop_tx() override {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        this->require();
        if (!tx_thread_.joinable() && !tx_running_.load()) return;
        tx_stop_ = true;
        for (auto& q : this->tx_) q.close();   // wakes writers and the transmit thread
        if (tx_thread_.joinable()) tx_thread_.join();
        tx_running_ = false;
        close_tx();
    }

    // The driver's destructor calls this: the threads must be gone before the driver's members are
    void close() override {
        std::lock_guard<std::recursive_mutex> life(this->life_);
        if (!this->handle_) return;
        try { stop_tx(); } catch (...) {}
        try { stop_rx(); } catch (...) {}
        std::lock_guard<std::mutex> lock(ctl_);   // not under a control call that is using the handle
        HandleT handle = this->handle_;
        this->handle_ = nullptr;
        close_handle(handle);
    }

    bool is_streaming() const override { return rx_running_.load(); }
    bool is_transmitting() const override { return tx_running_.load(); }
    uint64_t rx_overflows() const { return rx_overflows_.load(); }
    uint64_t rx_lost() const { return rx_lost_.load(); }   // samples the overflows lost (from the stream's timestamps)
    std::string rx_error() const {
        std::lock_guard<std::mutex> lock(err_m_);
        return rx_error_;
    }
    std::string tx_error() const override {
        std::lock_guard<std::mutex> lock(err_m_);
        return tx_error_;
    }

protected:
    // --- the driver's hooks ---
    // A HardwareError for something asked that can't be done
    virtual HardwareError invalid(const std::string& what) const = 0;
    // Throw unless `channels` can be streamed in this direction (see check_listed)
    virtual void check_channels(bool tx, const std::vector<size_t>& channels) const = 0;
    // Under life_, before the thread starts: set the stream up and start it (throwing leaves nothing started)
    virtual void open_rx() = 0;
    virtual void open_tx() = 0;
    // The threads: run until rx_stop_ / tx_stop_, or an error (set_rx_error / set_tx_error). They never take life_:
    // stop and close wait for them
    virtual void rx_loop() = 0;
    virtual void tx_loop() = 0;
    // stop_rx, before the thread is told to end (a vendor that wants its stream stopped while it is still being read)
    virtual void request_rx_stop() {}
    // After the thread is gone
    virtual void close_rx() = 0;
    virtual void close_tx() = 0;
    virtual void close_handle(HandleT handle) = 0;

    // The channels there are at all, listed once each
    void check_listed(const std::vector<size_t>& channels, size_t available, const char* what) const {
        for (size_t i = 0; i < channels.size(); i++) {
            if (channels[i] >= available) throw invalid(std::string(what) + ": no channel " + std::to_string(channels[i]));
            for (size_t j = 0; j < i; j++)
                if (channels[j] == channels[i]) throw invalid(std::string(what) + ": a channel is listed twice");
        }
    }

    void set_rx_error(const std::string& what) {
        std::lock_guard<std::mutex> lock(err_m_);
        rx_error_ = what;
    }
    void set_tx_error(const std::string& what) {
        std::lock_guard<std::mutex> lock(err_m_);
        tx_error_ = what;
    }

    // The transmit thread: fill `in` (a buffer per channel, all of one size) with the next block every channel has
    // queued, so they go out together and stay aligned as they were written. Waits a little for the slowest channel's
    // writer; then, once `started`, hands out a quarter block of silence (counted as underruns) to keep the radio fed.
    // Returns the samples per channel; 0: nothing to send, ask again. silence: set to whether it is that silence
    size_t gather_tx(std::vector<std::vector<hw::cfloat>>& in, bool started, bool* silence = nullptr) {
        const size_t nch = in.size(), block = in[0].size();
        auto ready = [&] {
            size_t n = block;
            for (size_t k = 0; k < nch; k++) n = std::min(n, this->tx_[k].available());
            return n;
        };
        size_t n = ready();
        if (silence) *silence = false;
        for (int i = 0; i < 20 && n == 0 && !tx_stop_.load(); i++) {
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
            n = ready();
        }
        if (n == 0) {
            if (!started || tx_stop_.load()) return 0;
            n = block / 4;
            if (silence) *silence = true;
            for (size_t k = 0; k < nch; k++) {
                std::fill(in[k].begin(), in[k].begin() + n, hw::cfloat(0.f, 0.f));
                this->tx_[k].note_underrun(n);
            }
        } else {
            for (size_t k = 0; k < nch; k++) this->tx_[k].read(in[k].data(), n, 0.0);
        }
        return n;
    }

    std::atomic<bool> rx_stop_{false}, tx_stop_{false};
    std::atomic<uint64_t> rx_overflows_{0}, rx_lost_{0};
    std::vector<size_t> rx_channels_{0}, tx_channels_{0};
    // Serialises control calls with close(), which frees the handle they use
    mutable std::mutex ctl_;

private:
    std::thread rx_thread_, tx_thread_;
    std::atomic<bool> rx_running_{false}, tx_running_{false};
    mutable std::mutex err_m_;
    std::string rx_error_, tx_error_;
};
