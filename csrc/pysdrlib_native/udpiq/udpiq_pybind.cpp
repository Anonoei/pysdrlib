#include <pybind11/pybind11.h>

#include <string>

#include "udpiq_device.hpp"
#include "hardware_pybind.hpp"

namespace py = pybind11;

PYBIND11_MODULE(_udpiq, m) {
    m.doc() = "UDP I/Q stream bindings (pybind11): the socket is read on a thread of the device's own, without the GIL";

    hw::register_errors(m, "UdpIqError", {
        {UDPIQ_ERROR_FAILED, "FAILED", ""},
        {UDPIQ_ERROR_BIND, "BIND", "Could not listen on the address: in use, not this machine's, or no permission"},
        {UDPIQ_ERROR_NOT_OPEN, "NOT_OPEN", ""},
        {UDPIQ_ERROR_BUSY, "BUSY", ""},
    });

    hw::bind_device<UdpIqDevice>(m, "device")
        .def_property_readonly("peer", &UdpIqDevice::peer)
        .def_property_readonly("datagrams", &UdpIqDevice::datagrams)
        .def_property_readonly("port", &UdpIqDevice::port)
        .def("set_rate", &UdpIqDevice::set_rate, py::arg("rate"),
             "The rate the stream is declared at (stamps the first sample of a stream)");

    m.def("listen", [](const std::string& host, uint16_t port, const std::string& group, const std::string& interface,
                       int rcvbuf_bytes, size_t datagram_bytes, const std::string& kind, int bits, int storage,
                       bool packed, bool big_endian) {
        const SampleFormat f = hw::make_format(kind, bits, storage, packed, big_endian);
        return hw::open_device<UdpIqDevice>([&](UdpIqDevice& d) {
            d.open(host, port, group, interface, rcvbuf_bytes, datagram_bytes, f);
        });
    }, py::arg("host"), py::arg("port"), py::arg("group"), py::arg("interface"), py::arg("rcvbuf_bytes"),
       py::arg("datagram_bytes"), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("packed") = false,
       py::arg("big_endian") = false,
       "Bind host:port (port 0: any free one, see device.port) and read raw I/Q datagrams in the given layout; "
       "`group` (non-empty): a multicast group to join on `interface`");
}
