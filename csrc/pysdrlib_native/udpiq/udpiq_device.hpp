#pragma once

#include <atomic>
#include <cstdint>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "hardware_wrapper.hpp"

enum UdpIqErrorCode {
    UDPIQ_ERROR_FAILED = -1101,    // a socket call failed; the message says which
    UDPIQ_ERROR_BIND = -1102,      // could not bind the address (in use, no permission, bad address) or join the group
    UDPIQ_ERROR_NOT_OPEN = -1103,
    UDPIQ_ERROR_BUSY = -1104,
};

// The socket of an open stream (opaque outside the .cpp: the platform's socket type lives there)
struct UdpIqConn;

// Raw interleaved I/Q in UDP datagrams (receive only). A thread of the device's own, from open to close, reads the
// socket and, while receiving, hands whole samples to the receive path (hardware_rx.hpp: complex64 conversion and the
// ring), never touching Python; what arrives while not receiving is discarded. A sample split across two datagrams is
// put back together. The socket is drained as fast as datagrams arrive: if Python reads too slowly the ring drops the
// oldest samples, the sender is never held up.
class UdpIqDevice : public HardwareDevice<UdpIqConn*> {
public:
    UdpIqDevice() = default;
    ~UdpIqDevice() override;

    // Bind `host`:`port` (port 0: any free one, see port()); with `group`, join that multicast group on `interface`
    void open(const std::string& host, uint16_t port, const std::string& group, const std::string& interface,
              int rcvbuf_bytes, size_t datagram_bytes, const SampleFormat& format);
    void close() override;

    SampleFormat rx_sample_format() const override { return format_; }

    void start_rx() override;
    void stop_rx() override;
    bool is_streaming() const override { return streaming_; }

    std::string peer() const;                          // "host:port" of the latest datagram's sender; "" before one
    uint64_t datagrams() const { return datagrams_; }  // received since open
    uint16_t port() const { return port_; }
    // The rate the stream is declared to run at: the first sample after a start is stamped with the wall-clock time of
    // its datagram's arrival, less what the datagram held
    void set_rate(double rate) { rate_ = rate; }

protected:
    HardwareError not_open_error() const override;

private:
    void io_loop();
    void receive(size_t got);

    SampleFormat format_{SampleKind::Float, 32, 32, false};
    std::thread io_;
    std::mutex stream_mutex_;          // start/stop/close
    mutable std::mutex peer_mutex_;
    std::string peer_;
    std::atomic<bool> stop_{false};
    std::atomic<bool> streaming_{false};
    std::atomic<bool> fresh_{false};   // a start: the thread forgets a split sample and stamps the next samples
    std::atomic<uint64_t> datagrams_{0};
    std::atomic<double> rate_{1e6};
    uint16_t port_ = 0;
    size_t datagram_bytes_ = 65536;
    std::vector<unsigned char> buf_;   // a datagram, after `carry_` bytes of a sample split by the previous one
    size_t carry_ = 0;
    bool stamp_next_ = false;          // (the receive thread's) the next samples are a stream's first
};
