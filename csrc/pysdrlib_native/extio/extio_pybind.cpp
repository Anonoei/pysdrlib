#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <memory>

#include "extio_device.hpp"
#include "hardware_pybind.hpp"

namespace py = pybind11;

PYBIND11_MODULE(_extio, m) {
    m.doc() = "RX888 (ExtIO_sddc) bindings (pybind11)";

    // Driver errors -> the pysdrlib.extio.lib.err hierarchy
    hw::register_errors(m, "ExtIOError", {
        {EXTIO_ERROR_INVALID_PARAM, "INVALID_PARAM", ""},
        {EXTIO_ERROR_NOT_FOUND, "NOT_FOUND", ""},
        {EXTIO_ERROR_NOT_OPEN, "NOT_OPEN", ""},
    });

    // (the controls wait for a start, stop or close on another thread, and may restart the stream: without the GIL)
    const auto nogil = py::call_guard<py::gil_scoped_release>();

    hw::bind_device<ExtIODevice>(m, "device")
        // tuning
        .def("set_freq", &ExtIODevice::set_freq, nogil)
        .def("set_sample_rate", &ExtIODevice::set_sample_rate, nogil)   // may restart the stream
        .def_static("sample_rate_range", &ExtIODevice::sample_rate_range)
        .def("pause_rx", &ExtIODevice::pause_rx, nogil)
        .def("resume_rx", &ExtIODevice::resume_rx, nogil)

        // device-specific controls
        .def("set_rx_rf_gain", &ExtIODevice::set_rx_rf_gain, nogil)
        .def("set_rx_if_gain", &ExtIODevice::set_rx_if_gain, nogil)
        .def("rx_gain_steps", &ExtIODevice::rx_gain_steps, nogil)
        .def("set_bias_t", &ExtIODevice::set_bias_t, nogil)
        .def("set_transfer", &ExtIODevice::set_transfer, nogil)
        .def("set_dither", &ExtIODevice::set_dither, nogil)
        .def("set_random", &ExtIODevice::set_random, nogil)
        .def("set_pga", &ExtIODevice::set_pga, nogil)

        // queries
        .def_property_readonly("name", py::cpp_function(&ExtIODevice::name, nogil))
        .def_property_readonly("firmware", py::cpp_function(&ExtIODevice::firmware, nogil))
        .def_property_readonly("is_vhf", py::cpp_function(&ExtIODevice::is_vhf, nogil));

    m.def("device_count", [] {
        py::gil_scoped_release release;
        return usb_device_count_devices();
    });

    m.def("open", [] {   // uploads firmware: takes seconds
        return hw::open_device<ExtIODevice>([](ExtIODevice& d) { d.open(); });
    });
    m.def("open_simulated", [](double tone_hz, double amplitude) {   // tests: see ExtIODevice::open_simulated
        return hw::open_device<ExtIODevice>([=](ExtIODevice& d) { d.open_simulated(tone_hz, amplitude); });
    }, py::arg("tone_hz"), py::arg("amplitude") = 0.5);
}
