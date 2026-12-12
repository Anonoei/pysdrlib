#pragma once

// pybind11 bindings every device shares. A device's own binding file only adds its controls:
//
//     PYBIND11_MODULE(_mydev, m) {
//         hw::register_errors(m, "MyRadioError", {{MY_ERROR_NOT_FOUND, "NOT_FOUND", ""}});
//         hw::bind_device<MyDevice>(m, "device")
//             .def("set_freq", &MyDevice::set_freq);
//         m.def("open", [] { return hw::open_device<MyDevice>([](MyDevice& d) { d.open(); }); });
//     }

#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>
#include <pybind11/stl.h>

#include <algorithm>
#include <cstring>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "hardware_convert.hpp"
#include "hardware_wrapper.hpp"

namespace hw {

namespace py = pybind11;

inline const char* kind_name(SampleKind k) {
    return k == SampleKind::Int ? "int" : k == SampleKind::UInt ? "uint" : "float";
}

// (kind, bits, storage, packed, big_endian), as pysdrlib.base.convert.SampleFormat has them
inline SampleFormat make_format(const std::string& kind, int bits, int storage, bool packed, bool big_endian) {
    if (kind != "int" && kind != "uint" && kind != "float")
        throw py::value_error("kind must be int, uint or float, not '" + kind + "'");
    SampleKind k = kind == "int" ? SampleKind::Int : kind == "uint" ? SampleKind::UInt : SampleKind::Float;
    SampleFormat f{k, bits, storage, packed, big_endian};
    check_format(f);   // std::invalid_argument -> ValueError
    return f;
}

// The bytes of a C-contiguous buffer (any dtype), as the memory a driver would hand over
inline std::pair<unsigned char*, size_t> contiguous_bytes(const py::buffer_info& info) {
    py::ssize_t expected = info.itemsize;
    for (py::ssize_t d = info.ndim - 1; d >= 0; --d) {
        if (info.shape[d] > 1 && info.strides[d] != expected) throw py::value_error("the buffer must be C-contiguous");
        expected *= info.shape[d];
    }
    return {static_cast<unsigned char*>(info.ptr), static_cast<size_t>(info.size * info.itemsize)};
}

// A device garbage-collected while open closes it, which joins the driver's threads and can take seconds (a USRP):
// without the GIL, so the rest of the program carries on meanwhile.
template <typename Device>
class GilSafe : public Device {
public:
    ~GilSafe() override {
        if (PyGILState_Check()) {
            py::gil_scoped_release release;
            try { this->close(); } catch (...) {}
        }
    }
};

// One row of a driver's error table: the vendor library's numeric `code`, the name of the Python class it becomes
// (several codes may share one name), and the class's docstring.
struct ErrorSpec {
    int code;
    const char* name;
    const char* doc;
};

// Raised C++ HardwareErrors become instances of the classes this makes, all subclasses of `base` (a
// `pysdrlib.err.Error`, so a program catches any radio's; NOT_OPEN is a `pysdrlib.err.NotOpen` too), in a
// module `pysdrlib.<device>.lib.err` the extension registers (so `except lib.err.NOT_FOUND` works). A code not in the
// table becomes the table's "OTHER" class if it has one, else `base`. Local to the binding module: every device throws
// the same C++ type, and a global translator would catch the other devices' errors.
//
//     hw::register_errors(m, "MyRadioError", {
//         {MY_ERROR_NOT_FOUND, "NOT_FOUND", "No unit matched"},
//         {MY_ERROR_BUSY, "BUSY", ""},
//     });
inline void register_errors(py::module_& m, const char* base, std::vector<ErrorSpec> table) {
    // pysdrlib.<device>.lib._<device> -> pysdrlib.<device>.lib.err
    std::string name = py::cast<std::string>(m.attr("__name__"));
    name = name.substr(0, name.rfind('.')) + ".err";
    py::module_ err = py::reinterpret_steal<py::module_>(PyImport_AddModule(name.c_str()));
    err.inc_ref();
    m.attr("err") = err;

    auto make = [&](const std::string& cls, const char* doc, PyObject* parent) {
        PyObject* e = PyErr_NewExceptionWithDoc((name + "." + cls).c_str(), doc && *doc ? doc : nullptr, parent, nullptr);
        if (!e) throw py::error_already_set();
        err.attr(cls.c_str()) = py::reinterpret_borrow<py::object>(e);
        return py::reinterpret_steal<py::object>(e);
    };
    py::module_ common = py::module_::import("pysdrlib.err");
    py::object root = make(base, "", py::object(common.attr("Error")).ptr());
    std::map<std::string, py::object> classes;
    // A translator is a plain function, so the table lives in storage of this module (every extension is built with
    // hidden visibility, so each has its own copy of these); kept for the life of the process
    static std::map<int, PyObject*> by_code;
    static PyObject* fallback;
    for (const auto& row : table) {
        auto it = classes.find(row.name);
        if (it == classes.end()) {
            py::object parent = std::string(row.name) == "NOT_OPEN"
                ? py::object(py::make_tuple(root, py::object(common.attr("NotOpen")))) : root;
            it = classes.emplace(row.name, make(row.name, row.doc, parent.ptr())).first;
        }
        by_code[row.code] = it->second.inc_ref().ptr();
    }
    auto other = classes.find("OTHER");
    fallback = (other != classes.end() ? other->second : root).inc_ref().ptr();
    py::register_local_exception_translator([](std::exception_ptr p) {
        try {
            if (p) std::rethrow_exception(p);
        } catch (const HardwareError& e) {
            auto it = by_code.find(e.code());
            PyErr_SetString(it != by_code.end() ? it->second : fallback, e.what());
        }
    });
}

// A new closed device whose open() has been run with the GIL released (opening can take seconds)
template <typename Device, typename OpenFn>
std::unique_ptr<Device> open_device(OpenFn&& open) {
    std::unique_ptr<Device> d(new GilSafe<Device>());
    py::gil_scoped_release release;
    open(*d);
    return d;
}

// The class with the interface of HardwareDevice: the receive queues (filled by the driver's thread, converted to
// complex64, no Python involved), streaming, and the counters the stream watchdog reads.
template <typename Device>
py::class_<Device> bind_device(py::module_& m, const char* name) {
    const auto nogil = py::call_guard<py::gil_scoped_release>();

    return py::class_<Device>(m, name)
        .def(py::init([] { return std::unique_ptr<Device>(new GilSafe<Device>()); }),
             "A closed device; use the module's open() to get an open one.")
        .def("close", &Device::close, nogil)
        .def_property_readonly("is_open", &Device::is_open)

        .def("start_rx", [](Device& d) { d.mark_rx_start(); d.start_rx(); }, nogil)
        .def("start_rx_after", &Device::start_rx_after, py::arg("delay"), nogil,
             "Start receiving `delay` seconds from now, to the microsecond (the wait runs here, without the GIL)")
        .def("rx_start_latency", [](const Device& d, size_t slot) -> py::object {
            auto first = d.rx_start_latency(slot);
            return first ? py::object(py::make_tuple(first->first, first->second)) : py::none();
        }, py::arg("slot") = 0,
           "(seconds from the last start to the first samples delivered, the samples of that delivery), or None before any")
        .def("stop_rx", &Device::stop_rx, nogil)
        .def("is_streaming", &Device::is_streaming, nogil)
        // (kind, significant bits, storage bits, packed): see pysdrlib.base.convert.SampleFormat
        .def("rx_sample_format", [](const Device& d) {
            SampleFormat f = d.rx_sample_format();
            return py::make_tuple(kind_name(f.kind), f.bits, f.storage_bits, f.packed);
        })

        // ---- buffered receive: the driver's thread converts to complex64 and queues, no Python involved ---- //
        .def("set_rx_buffer", [](Device& d, size_t samples, size_t slots) { return d.set_rx_buffer(samples, slots); },
             py::arg("samples"), py::arg("slots") = 1, nogil,
             "Queue up to `samples` complex samples (the oldest are dropped past that) in each of `slots` queues (one per "
             "channel of a multi-channel stream); discards pending ones. Returns the `total` of the first queue as it "
             "was discarded.")
        .def("flush_rx", [](Device& d, size_t slot) { return d.flush_rx(slot); }, py::arg("slot") = 0, nogil,
             "Discard everything queued in a slot, gaps and all; returns how many samples.")
        .def_property_readonly("rx_slots", &Device::rx_slots)
        .def("reset_rx_stats", [](Device& d) { d.reset_rx_stats(); })
        .def("read_rx", [](Device& d, py::object count, size_t slot) {
            // Oldest pending samples first (all if `count` is None); removes what it returns. Never spans a gap
            size_t want = d.rx_available(slot);
            if (!count.is_none()) want = std::min(want, count.cast<size_t>());
            py::array_t<cfloat> out(want);
            size_t got = 0;
            if (want) {
                py::gil_scoped_release release;
                got = d.read_rx(out.mutable_data(), want, nullptr, slot);
            }
            if (got == want) return out;
            py::array_t<cfloat> trimmed(got);   // another reader got there first
            if (got) std::memcpy(trimmed.mutable_data(), out.data(), got * sizeof(cfloat));
            return trimmed;
        }, py::arg("count") = py::none(), py::arg("slot") = 0)
        .def("read_rx_into", [](Device& d, py::array_t<cfloat, py::array::c_style> out, double timeout, size_t slot) {
            // The whole of a read in one call, GIL released: wait up to `timeout` seconds for len(out) samples (or all the
            // queue holds), move up to that many into `out` (no copy in between; a read never spans a gap), and read the
            // counters. Returns (count, index of the first sample, hardware stamps waiting for take_rx_stamps, then
            // rx_counters()'s five). A jump in the index from the end of the previous read is the number of samples
            // dropped in between.
            py::buffer_info info = out.request(true);
            const size_t want = static_cast<size_t>(info.size);
            cfloat* dst = static_cast<cfloat*>(info.ptr);
            size_t got = 0;
            uint64_t first = 0;
            RingStats s;
            {
                py::gil_scoped_release release;
                d.wait_rx(want, timeout, slot);
                got = d.read_rx(dst, want, &first, slot);
                s = d.rx_stats(slot);
            }
            return py::make_tuple(got, first, s.stamps, s.samples, s.total, s.dropped, s.max_chunk, s.seen ? s.age : -1.0);
        }, py::arg("out").noconvert(), py::arg("timeout"), py::arg("slot") = 0)   // (written to: never a converted copy)
        .def("rx_counters", [](const Device& d, size_t slot) {
            // (samples, total, dropped, max_chunk, age): what the stream watchdog needs, without rx_stats()'s dict.
            // age is -1 until something has been delivered.
            RingStats s = d.rx_stats(slot);
            return py::make_tuple(s.samples, s.total, s.dropped, s.max_chunk, s.seen ? s.age : -1.0);
        }, py::arg("slot") = 0)
        .def("wait_rx", [](Device& d, size_t samples, double timeout, size_t slot) {
            py::gil_scoped_release release;
            return d.wait_rx(samples, timeout, slot);
        }, py::arg("samples"), py::arg("timeout"), py::arg("slot") = 0,
           "Wait until `samples` are queued (at most the queue's size) or `timeout` seconds pass (negative: no limit); "
           "returns how many are queued.")
        .def("set_rx_ddc", &Device::set_rx_ddc, py::arg("in_rate"), py::arg("out_rate"),
             "A DDC between each receive queue and the stream from the next set_rx_buffer: rate in, rate wanted out (0: "
             "none). Returns the rate it makes")
        .def("set_rx_filter", &Device::set_rx_filter, py::arg("pass_"), py::arg("atten_db"), nogil,
             "The DDC's filter, from the next set_rx_buffer: its passband's edge (0.25-0.46 of the rate out) and the "
             "stopband's depth (40-140 dB)")
        .def("set_rx_shift", &Device::set_rx_shift, py::arg("hz"),
             "What the DDC moves to 0 Hz, from the stream's centre: at once")
        .def("add_rx_tap", &Device::add_rx_tap, py::arg("slot"), py::arg("in_rate"), py::arg("out_rate"), py::arg("offset"),
             py::arg("pass_"), py::arg("atten_db"), py::arg("capacity"),
             "Another DDC on the slot's stream, centred `offset` Hz from it, at `out_rate`, into a queue of `capacity` "
             "samples: the tap's number")
        .def("retarget_rx_tap", &Device::retarget_rx_tap, py::arg("id"), py::arg("in_rate"), py::arg("out_rate"),
             py::arg("pass_"), py::arg("atten_db"), "Make a tap again for a new rate in (its queue is discarded)")
        .def("remove_rx_tap", &Device::remove_rx_tap, py::arg("id"))
        .def("set_rx_tap_offset", [](Device& d, size_t id, double hz) { d.rx_tap(id)->set_offset(hz); }, py::arg("id"), py::arg("hz"))
        .def("read_rx_tap", [](Device& d, size_t id, size_t count, double timeout) {
            // (samples, the index of the first in the tap's stream): up to `count` samples, waiting up to `timeout` seconds for
            // that many (negative: no limit); a read never spans a gap, and an index that isn't the last read's end says
            // how many were lost between
            auto tap = d.rx_tap(id);
            size_t got = 0;
            uint64_t first = 0;
            py::array_t<cfloat> out(count);
            {
                py::gil_scoped_release release;
                tap->wait(count, timeout);
                got = tap->read(out.mutable_data(), count, &first);
            }
            if (got == count) return py::make_tuple(out, first);
            py::array_t<cfloat> trimmed(got);
            if (got) std::memcpy(trimmed.mutable_data(), out.data(), got * sizeof(cfloat));
            return py::make_tuple(trimmed, first);
        }, py::arg("id"), py::arg("count"), py::arg("timeout"))
        .def("flush_rx_tap", [](Device& d, size_t id) { return d.rx_tap(id)->discard(); }, py::arg("id"))
        .def("rx_tap_stats", [](Device& d, size_t id) {
            RingStats s = d.rx_tap(id)->stats();
            py::dict out;
            out["samples"] = s.samples;
            out["total"] = s.total;
            out["skipped"] = s.skipped;
            out["dropped"] = s.dropped;
            out["pending"] = s.pending;
            return out;
        }, py::arg("id"))
        .def("set_rx_notches", &Device::set_rx_notches, py::arg("notches"), py::arg("rate"),
             "Notches on the stream: (offset from its centre, width) in Hz each, for a stream at `rate`; replaces the last")
        .def("set_rx_gain_linear", &Device::set_rx_gain_linear, py::arg("gain"),
             "A gain (linear) on what each receive queue gets, from the next transfer")
        .def("set_rx_overload_level", &Device::set_rx_overload_level, py::arg("level"), nogil,
             "What counts as full scale in the input of a DDC, for take_rx_overload (a fraction of it)")
        .def("rx_overload", &Device::rx_overload, py::arg("slot") = 0, nogil,
             "(over, total): the samples of the input of a DDC at full scale, and all, counted so far")
        .def("rx_stats", [](const Device& d, size_t slot) {
            RingStats s = d.rx_stats(slot);
            py::dict out;
            out["samples"] = s.samples;
            out["total"] = s.total;
            out["skipped"] = s.skipped;
            out["dropped"] = s.dropped;
            out["pending"] = s.pending;
            out["reading"] = s.reading;
            out["max_chunk"] = s.max_chunk;
            out["calls"] = s.calls;
            out["busy"] = s.busy;
            out["age"] = s.seen ? py::object(py::float_(s.age)) : py::none();   // None: nothing delivered yet
            return out;
        }, py::arg("slot") = 0)

        // Test/bench hook: hand `data` (its first `valid` bytes, default all) to the receive path of `slot`, as a
        // driver's streaming thread does with each transfer. Returns what the driver gets back: 0, or -1 (no queue:
        // stop streaming)
        .def("dispatch_rx", [](Device& d, py::buffer data, py::object valid, size_t slot) {
            py::buffer_info info = data.request();
            const auto [ptr, bytes] = contiguous_bytes(info);
            const size_t n = valid.is_none() ? bytes : valid.cast<size_t>();
            if (n > bytes) throw py::value_error("valid is longer than data");
            py::gil_scoped_release release;
            return d.dispatch_rx(ptr, n, slot);
        }, py::arg("data"), py::arg("valid") = py::none(), py::arg("slot") = 0)
        // Test hook: `samples` lost before the queue, as a driver reports a hardware overflow (readers see the gap)
        .def("skip_rx", [](Device& d, size_t samples, size_t slot) { d.skip_rx(samples, slot); },
             py::arg("samples"), py::arg("slot") = 0)
        // The next sample delivered to `slot` was taken at `t` seconds by the radio's clock (a device fed from Python
        // stamps its blocks with this; a driver calls stamp_rx from its thread)
        .def("stamp_rx", [](Device& d, double t, size_t slot) { d.stamp_rx(t, slot); },
             py::arg("t"), py::arg("slot") = 0)
        // [(index, seconds)]: the hardware timestamps of a slot's stream since the last call (index counted like
        // read_rx_into's), oldest first
        .def("take_rx_stamps", [](Device& d, size_t slot) {
            py::list out;
            for (const auto& [index, t] : d.take_rx_stamps(slot)) out.append(py::make_tuple(index, t));
            return out;
        }, py::arg("slot") = 0);
}

// The `channel=0` argument of a per-channel control
inline auto channel_arg() { return py::arg("channel") = 0; }

// Controls that come in a receive and a transmit form (`set_rx_rate`, `set_tx_rate`), over a member
// `R (Device::*)(Dir, Args...)` taking the direction first: one call binds both, with the GIL released (a control may
// wait for a stream). `name` has a '%' where "rx" or "tx" goes ("set_%_rate"); `extra` are the arguments' py::arg()s,
// `channel_arg()` last. `Dir` is the driver's enum with RX and TX.
//
//     hw::def_dirs<Dir>(device, "set_%_rate", &MyDevice::set_rate, py::arg("rate"), hw::channel_arg());
template <typename Dir, typename Cls, typename Fn, typename Device, typename... Args, typename... Extra>
void def_dirs_impl(Cls& cls, const std::string& name, Fn fn, const Extra&... extra) {
    for (Dir dir : {Dir::RX, Dir::TX}) {
        std::string n = name;
        n.replace(n.find('%'), 1, dir == Dir::RX ? "rx" : "tx");
        cls.def(n.c_str(), [dir, fn](Device& d, Args... a) { return (d.*fn)(dir, a...); }, extra...,
                py::call_guard<py::gil_scoped_release>());
    }
}
template <typename Dir, typename Cls, typename R, typename Device, typename... Args, typename... Extra>
void def_dirs(Cls& cls, const std::string& name, R (Device::*fn)(Dir, Args...), const Extra&... extra) {
    def_dirs_impl<Dir, Cls, decltype(fn), Device, Args...>(cls, name, fn, extra...);
}
template <typename Dir, typename Cls, typename R, typename Device, typename... Args, typename... Extra>
void def_dirs(Cls& cls, const std::string& name, R (Device::*fn)(Dir, Args...) const, const Extra&... extra) {
    def_dirs_impl<Dir, Cls, decltype(fn), Device, Args...>(cls, name, fn, extra...);
}

// The transmit side every transmitting device shares (HardwareDevice's queues): bind it to a class from bind_device
//     auto dev = hw::bind_device<MyDevice>(m, "device"); ...; hw::bind_tx(dev);
template <typename Device>
void bind_tx(py::class_<Device>& cls) {
    const auto nogil = py::call_guard<py::gil_scoped_release>();
    cls.def("set_tx_buffer", &Device::set_tx_buffer, py::arg("samples"))
        .def("hold_tx", &Device::hold_tx, py::arg("delay"),
             "Hold what is written back for `delay` seconds from now (after set_tx_buffer, before start_tx)")
        .def("start_tx", &Device::start_tx, nogil)
        .def("stop_tx", &Device::stop_tx, nogil)
        .def("is_transmitting", &Device::is_transmitting, nogil)
        .def("write_tx", [](Device& d, py::array_t<cfloat, py::array::c_style | py::array::forcecast> samples,
                            double timeout, size_t slot) {
            py::buffer_info info = samples.request();
            const size_t n = static_cast<size_t>(info.size);
            const cfloat* src = static_cast<const cfloat*>(info.ptr);
            py::gil_scoped_release release;
            return d.write_tx(src, n, timeout, slot);
        }, py::arg("samples"), py::arg("timeout") = -1.0, py::arg("slot") = 0,
           "Queue complex64 samples for the `slot`-th transmit channel, waiting up to `timeout` seconds (negative: no "
           "limit) for room; returns how many were queued.")
        .def("tx_stats", [](Device& d, size_t slot) {
            const auto s = d.tx_stats(slot);
            py::dict out;
            out["written"] = s.written;
            out["sent"] = s.sent;
            out["underruns"] = s.underruns;
            out["pending"] = s.pending;
            out["async_errors"] = d.tx_async_errors();
            return out;
        }, py::arg("slot") = 0)
        .def("tx_error", &Device::tx_error, nogil);
}

}  // namespace hw
