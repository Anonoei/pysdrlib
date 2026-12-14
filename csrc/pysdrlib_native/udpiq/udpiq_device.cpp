#include "udpiq_device.hpp"

#include <chrono>
#include <cstring>

#include "hardware_sockets.hpp"

struct UdpIqConn {
    sock_t sock = NO_SOCKET;
};

namespace {

constexpr int POLL_MS = 100;   // how soon the thread notices a stop

double wall_now() {
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

}  // namespace

UdpIqDevice::~UdpIqDevice() {
    try { close(); } catch (...) {}
}

HardwareError UdpIqDevice::not_open_error() const {
    return HardwareError(UDPIQ_ERROR_NOT_OPEN, "the UDP IQ stream is not open");
}

void UdpIqDevice::open(const std::string& host, uint16_t port, const std::string& group, const std::string& interface,
                       int rcvbuf_bytes, size_t datagram_bytes, const SampleFormat& format) {
    close();
    hw::check_format(format);
    sockets_init(UDPIQ_ERROR_FAILED);
    AddrInfo addrs;
    resolve(addrs, host, port, true, SOCK_DGRAM, IPPROTO_UDP, UDPIQ_ERROR_BIND);
    std::string why = "no address";
    const std::string where = (host.empty() ? "*" : host) + ":" + std::to_string(port);
    for (addrinfo* ai = addrs.list; ai; ai = ai->ai_next) {
        sock_t s = socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (s == NO_SOCKET) {
            why = sock_strerror(sock_errno());
            continue;
        }
        if (!group.empty()) {   // several receivers of one group share its port
            int on = 1;
            setsockopt(s, SOL_SOCKET, SO_REUSEADDR, reinterpret_cast<const char*>(&on), sizeof(on));
        }
        set_rcvbuf(s, rcvbuf_bytes);   // (the system may give less)
        if (bind(s, ai->ai_addr, static_cast<socklen_t>(ai->ai_addrlen)) != 0) {
            why = sock_strerror(sock_errno());
            sock_close(s);
            continue;
        }
        if (!group.empty()) {
            ip_mreq mreq{};
            if (inet_pton(AF_INET, group.c_str(), &mreq.imr_multiaddr) != 1 ||
                inet_pton(AF_INET, interface.c_str(), &mreq.imr_interface) != 1 ||
                setsockopt(s, IPPROTO_IP, IP_ADD_MEMBERSHIP, reinterpret_cast<const char*>(&mreq), sizeof(mreq)) != 0) {
                why = "cannot join " + group + ": " + sock_strerror(sock_errno());
                sock_close(s);
                continue;
            }
        }
        auto* c = new UdpIqConn;
        c->sock = s;
        port_ = local_port(s);
        format_ = format;
        datagram_bytes_ = datagram_bytes;
        datagrams_ = 0;
        carry_ = 0;
        buf_.assign(datagram_bytes + format.bytes_per_sample(), 0);
        {
            std::lock_guard<std::mutex> lock(peer_mutex_);
            peer_.clear();
        }
        handle_ = c;
        stop_ = false;
        io_ = std::thread([this] { io_loop(); });   // drains from now until close()
        return;
    }
    throw HardwareError(UDPIQ_ERROR_BIND, "cannot listen for UDP on " + where + ": " + why);
}

void UdpIqDevice::close() {
    std::lock_guard<std::mutex> lock(stream_mutex_);
    if (!handle_) return;
    if (io_.joinable()) {
        if (io_.get_id() == std::this_thread::get_id())
            throw HardwareError(UDPIQ_ERROR_BUSY, "close cannot be called from the receive callback");
        stop_ = true;
        io_.join();
    }
    UdpIqConn* c = handle_;
    handle_ = nullptr;
    if (c->sock != NO_SOCKET) sock_close(c->sock);
    delete c;
    streaming_ = false;
}

void UdpIqDevice::start_rx() {
    std::lock_guard<std::mutex> lock(stream_mutex_);
    require();   // under the lock: close() on another thread frees what the receive thread would use
    if (streaming_) throw HardwareError(UDPIQ_ERROR_BUSY, "the UDP IQ stream is already receiving");
    fresh_ = true;
    streaming_ = true;
}

void UdpIqDevice::stop_rx() {
    std::lock_guard<std::mutex> lock(stream_mutex_);
    require();
    streaming_ = false;
}

std::string UdpIqDevice::peer() const {
    std::lock_guard<std::mutex> lock(peer_mutex_);
    return peer_;
}

// `got` new bytes are in buf_ after the carried ones: queue the whole samples, keep a split one
void UdpIqDevice::receive(size_t got) {
    if (fresh_.exchange(false)) {   // a new stream: what a previous one left split is not part of it
        if (carry_) std::memmove(buf_.data(), buf_.data() + carry_, got);
        carry_ = 0;
        stamp_next_ = true;
    }
    const size_t bps = format_.bytes_per_sample();
    const size_t total = carry_ + got;
    const size_t whole = total - total % bps;
    if (whole && streaming_) {
        if (stamp_next_) {   // the first sample of the stream: when the datagram holding it arrived, less what it held
            stamp_next_ = false;
            stamp_rx(wall_now() - static_cast<double>(whole / bps) / rate_, 0);
        }
        if (dispatch_rx(buf_.data(), whole) != 0) streaming_ = false;   // no queue to take it
    }
    carry_ = streaming_ ? total - whole : 0;   // (discarded, not kept to be joined to the stream's first)
    if (carry_) std::memmove(buf_.data(), buf_.data() + whole, carry_);
}

void UdpIqDevice::io_loop() {
    UdpIqConn* c = handle_;   // valid until close(), which joins this thread first
    while (!stop_) {
        pollfd p{};
        p.fd = c->sock;
        p.events = POLLIN;
        const int r = sock_poll(&p, 1, POLL_MS);
        if (r == 0) continue;
        if (r < 0) {
            if (interrupted(sock_errno())) continue;
            return;   // the socket failed
        }
        sockaddr_storage from{};
        socklen_t len = sizeof(from);
        const long n = static_cast<long>(recvfrom(c->sock, reinterpret_cast<char*>(buf_.data() + carry_),
                                                  static_cast<int>(datagram_bytes_), 0,
                                                  reinterpret_cast<sockaddr*>(&from), &len));
        if (n < 0) {
            if (interrupted(sock_errno())) continue;
            return;
        }
        {
            const std::string who = addr_text(reinterpret_cast<sockaddr*>(&from), len);
            std::lock_guard<std::mutex> lock(peer_mutex_);
            if (who != peer_) peer_ = who;
        }
        ++datagrams_;
        receive(static_cast<size_t>(n));
    }
}
