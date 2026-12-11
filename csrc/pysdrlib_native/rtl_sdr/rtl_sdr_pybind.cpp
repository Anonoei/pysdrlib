#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <memory>

#include "rtl_sdr_device.hpp"
#include "hardware_pybind.hpp"

namespace py = pybind11;

PYBIND11_MODULE(_rtl_sdr, m) {
    m.doc() = "RTL-SDR bindings (pybind11)";

    // librtlsdr errors -> the pysdrlib.rtl_sdr.lib.err hierarchy
    hw::register_errors(m, "RTLSDRError", {
        {RTLSDR_ERROR_INVALID_PARAM, "INVALID_PARAM", ""},
        {RTLSDR_ERROR_NOT_FOUND, "NOT_FOUND", ""},
        {RTLSDR_ERROR_NOT_OPEN, "NOT_OPEN", ""},
        {RTLSDR_ERROR_OPEN_FAILED, "OPEN_FAILED",
         "The dongle is there but could not be opened: no permission, or something else has it"},
        {RTLSDR_ERROR_BUSY, "BUSY", ""},
    });

    // (the controls wait for a start, stop or close on another thread: without the GIL)
    const auto nogil = py::call_guard<py::gil_scoped_release>();

    hw::bind_device<RTLSDRDevice>(m, "device")
        // tuning
        .def("set_transfer", &RTLSDRDevice::set_transfer, nogil)
        .def("set_freq", &RTLSDRDevice::set_freq, nogil)
        .def("set_sample_rate", &RTLSDRDevice::set_sample_rate, nogil)
        .def("set_freq_correction", &RTLSDRDevice::set_freq_correction, nogil)

        // device-specific controls
        .def("set_rx_rf_gain", &RTLSDRDevice::set_rx_rf_gain, nogil)
        .def("set_agc", &RTLSDRDevice::set_agc, nogil)
        .def("set_bias_t", &RTLSDRDevice::set_bias_t, nogil)

        // queries
        .def("gains", &RTLSDRDevice::gains, nogil)
        .def_property_readonly("tuner", py::cpp_function(&RTLSDRDevice::tuner, nogil))
        .def("usb_strings", &RTLSDRDevice::usb_strings, nogil)
        .def_property_readonly("transfer_samples", &RTLSDRDevice::transfer_samples);

    m.def("device_count", [] { return rtlsdr_device_count(); });
    m.def("device_info", &rtlsdr_device_info);   // (name, manufacturer, product, serial)

    m.def("open", [](uint32_t index) {
        return hw::open_device<RTLSDRDevice>([&](RTLSDRDevice& d) { d.open(index); });
    }, py::arg("index") = 0);
    m.def("open_by_serial", [](const std::string& serial) {
        return hw::open_device<RTLSDRDevice>([&](RTLSDRDevice& d) { d.open_by_serial(serial); });
    });
}
