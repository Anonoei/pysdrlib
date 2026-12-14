#pragma once
// The platform's sockets, the same on every platform from here on (the network devices: tcpiq, udpiq)
#include <cstdint>
#include <mutex>
#include <string>

#include "hardware_wrapper.hpp"

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
using sock_t = SOCKET;
static const sock_t NO_SOCKET = INVALID_SOCKET;
[[maybe_unused]] static int sock_close(sock_t s) { return closesocket(s); }
[[maybe_unused]] static int sock_poll(pollfd* p, unsigned long n, int ms) { return WSAPoll(p, n, ms); }
[[maybe_unused]] static int sock_errno() { return WSAGetLastError(); }
[[maybe_unused]] static bool interrupted(int e) { return e == WSAEINTR || e == WSAEWOULDBLOCK; }
[[maybe_unused]] static bool in_progress(int e) { return e == WSAEWOULDBLOCK || e == WSAEINPROGRESS; }
[[maybe_unused]] static void set_blocking(sock_t s, bool blocking) {
    u_long nb = blocking ? 0 : 1;
    ioctlsocket(s, FIONBIO, &nb);
}
[[maybe_unused]] static std::string sock_strerror(int e) { return "error " + std::to_string(e); }
[[maybe_unused]] static void sockets_init(int error_code) {
    static std::once_flag once;
    std::call_once(once, [error_code] {
        WSADATA data;
        if (WSAStartup(MAKEWORD(2, 2), &data) != 0) throw HardwareError(error_code, "WSAStartup failed");
    });
}
#else
#include <arpa/inet.h>
#include <cerrno>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>
using sock_t = int;
static const sock_t NO_SOCKET = -1;
[[maybe_unused]] static int sock_close(sock_t s) { return ::close(s); }
[[maybe_unused]] static int sock_poll(pollfd* p, nfds_t n, int ms) { return ::poll(p, n, ms); }
[[maybe_unused]] static int sock_errno() { return errno; }
[[maybe_unused]] static bool interrupted(int e) { return e == EINTR || e == EAGAIN || e == EWOULDBLOCK; }
[[maybe_unused]] static bool in_progress(int e) { return e == EINPROGRESS; }
[[maybe_unused]] static void set_blocking(sock_t s, bool blocking) {
    int flags = fcntl(s, F_GETFL, 0);
    fcntl(s, F_SETFL, blocking ? (flags & ~O_NONBLOCK) : (flags | O_NONBLOCK));
}
[[maybe_unused]] static std::string sock_strerror(int e) { return std::strerror(e); }
[[maybe_unused]] static void sockets_init(int) {}
#endif


struct AddrInfo {
    addrinfo* list = nullptr;
    ~AddrInfo() { if (list) freeaddrinfo(list); }
};

// Resolve `host`:`port` (an empty host: any address, when `passive`); throws HardwareError(error_code) when it can't
inline void resolve(AddrInfo& out, const std::string& host, uint16_t port, bool passive, int socktype, int protocol,
                    int error_code) {
    addrinfo hints{};
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = socktype;
    hints.ai_protocol = protocol;
    if (passive) hints.ai_flags = AI_PASSIVE;
    const std::string service = std::to_string(port);
    int r = getaddrinfo(host.empty() ? nullptr : host.c_str(), service.c_str(), &hints, &out.list);
    if (r != 0 || !out.list)
        throw HardwareError(error_code, "cannot resolve '" + host + "': " + gai_strerror(r));
}

inline void set_rcvbuf(sock_t s, int bytes) {
    setsockopt(s, SOL_SOCKET, SO_RCVBUF, reinterpret_cast<const char*>(&bytes), sizeof(bytes));
}

inline std::string addr_text(const sockaddr* sa, socklen_t len) {
    char host[NI_MAXHOST] = {0}, serv[NI_MAXSERV] = {0};
    if (getnameinfo(sa, len, host, sizeof(host), serv, sizeof(serv), NI_NUMERICHOST | NI_NUMERICSERV) != 0) return "?";
    std::string h = host;
    if (h.find(':') != std::string::npos) h = "[" + h + "]";   // IPv6
    return h + ":" + serv;
}

inline uint16_t local_port(sock_t s) {
    sockaddr_storage local{};
    socklen_t len = sizeof(local);
    if (getsockname(s, reinterpret_cast<sockaddr*>(&local), &len) != 0) return 0;
    return ntohs(local.ss_family == AF_INET6 ? reinterpret_cast<sockaddr_in6*>(&local)->sin6_port
                                             : reinterpret_cast<sockaddr_in*>(&local)->sin_port);
}

