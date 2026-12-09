// pysdrlib.base.lib._samples: the sample conversion and the sample ring, in C++, for pysdrlib.base.convert
// and pysdrlib.base.buffer. The devices' receive path (include/hardware_rx.hpp) runs the same code, so what
// Python converts and buffers is exactly what a driver thread does.
#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>

#include <atomic>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <string>

#include "dsp/ddc.hpp"
#include "hardware_convert.hpp"
#include "hardware_pybind.hpp"
#include "hardware_ring.hpp"
#include "hardware_shm.hpp"

namespace py = pybind11;
using namespace hw;

namespace {

// The bytes of a C-contiguous buffer (any dtype), as the memory a driver would hand over
std::pair<const unsigned char*, size_t> contiguous_bytes(const py::buffer_info& info) {
    py::ssize_t expected = info.itemsize;
    for (py::ssize_t d = info.ndim - 1; d >= 0; --d) {
        if (info.shape[d] > 1 && info.strides[d] != expected) throw py::value_error("raw samples must be C-contiguous");
        expected *= info.shape[d];
    }
    return {static_cast<const unsigned char*>(info.ptr), static_cast<size_t>(info.size * info.itemsize)};
}

// A ShmRing over a buffer the caller maps (a multiprocessing.shared_memory segment): it keeps the buffer exported until
// release(), so the owner must release() before it closes the segment. release() may come while other threads are in a
// call (a device closed while one is being read): it waits for them, and later calls raise ValueError.
class PyShmRing {
public:
    PyShmRing(py::buffer buf, py::object capacity, uint64_t stream_id)
        : info_(std::make_unique<py::buffer_info>(buf.request(true))) {
        const size_t size = static_cast<size_t>(info_->size * info_->itemsize);
        if (capacity.is_none()) ring_ = std::make_unique<ShmRing>(info_->ptr, size);
        else ring_ = std::make_unique<ShmRing>(info_->ptr, size, capacity.cast<uint64_t>(), stream_id);
    }
    // `f(ring)`, with the ring kept from being released meanwhile. `f` must not need the GIL if the caller released it
    template <typename F>
    auto use(F&& f) {
        if (!releasing_.load()) {
            std::shared_lock<std::shared_mutex> lock(m_);
            if (ring_) return f(*ring_);
        }
        throw py::value_error("the ring is released");
    }
    void release() {   // with the GIL
        releasing_ = true;   // no new calls: a stream of them could keep the lock shared for good
        {
            py::gil_scoped_release nogil;
            std::unique_lock<std::shared_mutex> lock(m_);
            ring_.reset();
        }
        info_.reset();
    }
private:
    std::shared_mutex m_;   // shared: using the ring; exclusive: releasing it
    std::atomic<bool> releasing_{false};
    std::unique_ptr<py::buffer_info> info_;
    std::unique_ptr<ShmRing> ring_;
};

// A device with no hardware: everything a native driver has (the receive queues, conversion and counters of
// HardwareDevice) and nothing else. Whatever owns it feeds it with `dispatch_rx`, as a driver's streaming thread does:
// pysdrlib.sim, so the simulated radio runs on the same receive path as a real one.
class NullDevice : public HardwareDevice<void*> {
public:
    NullDevice() { handle_ = this; }
    void set_format(const SampleFormat& f) {
        if (rx_[0].enabled()) throw py::value_error("set the format before the first set_rx_buffer");
        check_format(f);
        format_ = f;
    }
    void close() override { handle_ = nullptr; streaming_ = false; }
    SampleFormat rx_sample_format() const override { return format_; }
    void start_rx() override { require(); streaming_ = true; }
    void stop_rx() override { streaming_ = false; }
    bool is_streaming() const override { return streaming_; }

protected:
    HardwareError not_open_error() const override { return HardwareError(-1, "the device is closed"); }

private:
    SampleFormat format_{SampleKind::Int, 8, 8, false};
    std::atomic<bool> streaming_{false};
};

}  // namespace

PYBIND11_MODULE(_samples, m) {
    m.doc() = "Sample conversion and ring buffer (pybind11)";

    // The queues (channels of one stream) a device has in each direction (HardwareDevice)
    m.attr("MAX_RX_SLOTS") = NullDevice::MAX_RX_SLOTS;
    m.attr("MAX_TX_SLOTS") = NullDevice::MAX_TX_SLOTS;

    hw::bind_device<NullDevice>(m, "NullDevice")
        .def("set_format", [](NullDevice& d, const std::string& kind, int bits, int storage, bool packed) {
            d.set_format(make_format(kind, bits, storage, packed, false));
        }, "The layout of the raw samples `dispatch_rx` is given (default int8), before the first set_rx_buffer");

    // Which build of the conversion's loops runs here (convert/loops.inl), and what the CPU has
    m.def("simd", [] { return std::string(converter().avx2 ? "avx2" : "generic"); },
          "The build of the conversion's loops this process runs: \"avx2\" or \"generic\" (PYSDRLIB_SIMD caps it)");
    m.def("cpu", [] {
        py::dict d;
        d["avx2"] = hw::cpu().avx2;
        return d;
    }, "What the CPU has that the conversion can use: {\"avx2\": bool}");

    // raw bytes in `kind/bits/storage/packed/big_endian` layout -> complex64 in [-1, 1]. `valid` is how many
    // bytes of `raw` count (default all); a trailing partial sample is ignored.
    m.def("decode", [](py::buffer raw, const std::string& kind, int bits, int storage, bool packed, bool big_endian,
                       py::object valid) {
        const SampleFormat f = make_format(kind, bits, storage, packed, big_endian);
        py::buffer_info info = raw.request();
        auto [ptr, nbytes] = contiguous_bytes(info);
        if (!valid.is_none()) nbytes = std::min<size_t>(nbytes, std::max<py::ssize_t>(0, valid.cast<py::ssize_t>()));
        const size_t count = nbytes / f.bytes_per_sample();
        py::array_t<cfloat> out(count);
        if (count) {
            py::gil_scoped_release release;
            decode_samples(f, ptr, count, out.mutable_data());
        }
        return out;
    }, py::arg("raw"), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("packed") = false,
       py::arg("big_endian") = false, py::arg("valid") = py::none());

    // `decode` into a complex64 array of the caller's: as many samples as both hold; returns how many
    m.def("decode_into", [](py::buffer raw, py::array_t<cfloat, py::array::c_style> out, const std::string& kind, int bits,
                            int storage, bool packed, bool big_endian) {
        const SampleFormat f = make_format(kind, bits, storage, packed, big_endian);
        py::buffer_info info = raw.request();
        auto [ptr, nbytes] = contiguous_bytes(info);
        py::buffer_info dst = out.request(true);
        const size_t count = std::min<size_t>(nbytes / f.bytes_per_sample(), static_cast<size_t>(dst.size));
        if (count) {
            py::gil_scoped_release release;
            decode_samples(f, ptr, count, static_cast<cfloat*>(dst.ptr));
        }
        return count;
    }, py::arg("raw"), py::arg("out"), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("packed") = false,
       py::arg("big_endian") = false);

    // complex64 -> raw bytes (uint8) in that layout, rounded to the nearest value and clamped to its range
    m.def("encode", [](py::array_t<cfloat, py::array::c_style | py::array::forcecast> iq, const std::string& kind, int bits,
                       int storage, bool packed, bool big_endian) {
        const SampleFormat f = make_format(kind, bits, storage, packed, big_endian);
        const size_t count = static_cast<size_t>(iq.size());
        py::array_t<unsigned char> out(count * f.bytes_per_sample());
        if (count) {
            py::gil_scoped_release release;
            encode_samples(f, iq.data(), count, out.mutable_data());
        }
        return out;
    }, py::arg("iq"), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("packed") = false,
       py::arg("big_endian") = false);

    m.def("outside", [](py::array_t<cfloat, py::array::c_style | py::array::forcecast> iq, const std::string& kind, int bits,
                        int storage) {
        const SampleFormat f = make_format(kind, bits, storage, false, false);
        const size_t count = static_cast<size_t>(iq.size());
        py::gil_scoped_release release;
        return outside_samples(f, iq.data(), count);
    }, py::arg("iq"), py::arg("kind"), py::arg("bits"), py::arg("storage"),
       "How many components (I or Q) of `iq` `encode` would saturate to this format's range: outside it before "
       "rounding, or NaN. Integer formats of 8 or 16 bits, not packed (ValueError for another).");

    py::class_<Ring>(m, "Ring", "Thread-safe ring of complex64 samples that drops the oldest when full.")
        .def(py::init<>())
        .def("reset", [](Ring& r, size_t size) { r.reset(size); },
             "Set the capacity; discards pending samples and clears `dropped`.")
        .def("update", [](Ring& r, py::array_t<cfloat, py::array::c_style | py::array::forcecast> samples) {
            py::gil_scoped_release release;
            r.write(samples.data(), static_cast<size_t>(samples.size()));
        }, "Append samples, dropping the oldest pending ones if capacity is exceeded.")
        .def("read", [](Ring& r, py::object count) {
            size_t want = r.available();
            if (!count.is_none()) want = std::min<size_t>(want, std::max<py::ssize_t>(0, count.cast<py::ssize_t>()));
            py::array_t<cfloat> out(want);
            size_t got = 0;
            if (want) {
                py::gil_scoped_release release;
                got = r.read(out.mutable_data(), want);
            }
            if (got == want) return out;
            py::array_t<cfloat> trimmed(got);   // another reader got there first
            if (got) std::memcpy(trimmed.mutable_data(), out.data(), got * sizeof(cfloat));
            return trimmed;
        }, py::arg("count") = py::none(), "Remove and return up to `count` of the oldest pending samples (all if None).")
        .def("read_indexed", [](Ring& r, size_t count) {
            py::array_t<cfloat> out(count);
            size_t got = 0;
            uint64_t first = 0;
            {
                py::gil_scoped_release release;
                got = r.read(out.mutable_data(), count, &first);
            }
            if (got != count) {
                py::array_t<cfloat> trimmed(got);
                if (got) std::memcpy(trimmed.mutable_data(), out.data(), got * sizeof(cfloat));
                return py::make_tuple(trimmed, first);
            }
            return py::make_tuple(out, first);
        }, py::arg("count"), "(samples, index of the first): up to `count` of the oldest pending samples.")
        .def("wait", [](Ring& r, size_t count, double timeout) {
            py::gil_scoped_release release;
            return r.wait(count, timeout);
        }, py::arg("count"), py::arg("timeout"),
           "Wait until `count` samples are pending (at most the capacity) or `timeout` seconds pass (negative: no "
           "limit); returns how many are pending.")
        .def_property_readonly("total", [](const Ring& r) { return r.stats().total; },
                               "Samples written since reset(): the index the next one gets.")
        .def_property_readonly("age", [](const Ring& r) {
            RingStats st = r.stats();
            return st.seen ? py::object(py::float_(st.age)) : py::object(py::none());
        }, "Seconds since the last write (None: nothing written since reset_stats).")
        .def("skip", [](Ring& r, size_t n) { r.skip(n); }, py::arg("count"),
             "Record `count` samples lost before the ring: they take indices (a reader sees the jump) but no room.")
        .def_property_readonly("available", &Ring::available)
        .def_property_readonly("capacity", &Ring::capacity)
        .def_property_readonly("dropped", &Ring::dropped)
        .def("clear_dropped", &Ring::clear_dropped, "Return the dropped count and reset it to 0.");

    using hw::dsp::Ddc;
    py::class_<Ddc>(m, "Ddc", "pysdrlib's digital down-converter (csrc/pysdrlib_native/include/dsp/ddc.hpp): any rate out, exact.")
        .def(py::init<double, double, bool, double, double>(), py::arg("in_rate"), py::arg("out_rate"), py::arg("real") = false,
             py::arg("pass_") = 0.4, py::arg("atten_db") = 100.0)
        .def_property_readonly("in_rate", &Ddc::in_rate)
        .def_property_readonly("out_rate", &Ddc::out_rate)
        .def_property_readonly("real", &Ddc::real)
        .def_property_readonly("delay", &Ddc::delay)
        .def_property_readonly("pending", &Ddc::pending)
        .def_property_readonly("fft_sizes", [](const Ddc& d) {
            py::list sizes;
            for (size_t k = 0; k < d.stages(); k++) sizes.append(d.fft_size(k));
            return sizes;
        })
        .def_property("shift", &Ddc::shift, &Ddc::set_shift)
        .def("process", [](Ddc& d, py::array samples) {
            std::vector<cfloat> out;
            if (d.real()) {
                auto in = py::array_t<float, py::array::c_style | py::array::forcecast>::ensure(samples);
                if (!in) throw py::type_error("real input: float32 samples");
                py::gil_scoped_release release;
                d.process(in.data(), static_cast<size_t>(in.size()), out);
            } else {
                auto in = py::array_t<cfloat, py::array::c_style | py::array::forcecast>::ensure(samples);
                if (!in) throw py::type_error("complex input: complex64 samples");
                py::gil_scoped_release release;
                d.process(reinterpret_cast<const float*>(in.data()), static_cast<size_t>(in.size()), out);
            }
            py::array_t<cfloat> result(out.size());
            if (!out.empty()) std::memcpy(result.mutable_data(), out.data(), out.size() * sizeof(cfloat));
            return result;
        }, py::arg("samples"))
        .def("skip", &Ddc::skip, py::arg("count"))
        .def("reset", &Ddc::reset);

    m.def("shm_segment_size", [](uint64_t capacity) { return ShmRing::segment_size(capacity); }, py::arg("capacity"),
          "Bytes of memory a ShmRing of `capacity` samples needs.");

    py::class_<PyShmRing>(m, "ShmRing", "Complex64 samples in memory that several processes map: one writer, any number of "
                                        "readers with a cursor each (see hardware_shm.hpp).")
        .def(py::init<py::buffer, py::object, uint64_t>(), py::arg("buffer"), py::arg("capacity") = py::none(),
             py::arg("stream_id") = 0,
             "With `capacity`, the writer: lays the ring out in `buffer` (zeroed, ShmRing.segment_size(capacity) bytes). "
             "Without, a reader of one a writer laid out.")
        .def_property_readonly("capacity", [](PyShmRing& r) { return r.use([](ShmRing& s) { return s.capacity(); }); })
        .def_property_readonly("stream_id", [](PyShmRing& r) { return r.use([](ShmRing& s) { return s.stream_id(); }); })
        .def_property_readonly("head", [](PyShmRing& r) { return r.use([](ShmRing& s) { return s.head(); }); },
                               "The stream index after the newest published sample.")
        .def_property_readonly("closed", [](PyShmRing& r) { return r.use([](ShmRing& s) { return s.closed(); }); })
        .def("close", [](PyShmRing& r) { r.use([](ShmRing& s) { s.close(); }); }, "Writer: no more samples are coming.")
        .def("publish", [](PyShmRing& r, py::array_t<cfloat, py::array::c_style | py::array::forcecast> samples, uint64_t first) {
            py::buffer_info info = samples.request();
            const cfloat* src = static_cast<const cfloat*>(info.ptr);
            const uint64_t n = static_cast<uint64_t>(info.size);
            py::gil_scoped_release release;
            r.use([&](ShmRing& ring) { ring.publish(src, n, first); });
        }, py::arg("samples"), py::arg("first"),
           "Writer: append samples whose first has stream index `first` (at or after head; later records a gap).")
        .def("read", [](PyShmRing& r, py::array_t<cfloat, py::array::c_style> out, uint64_t pos) {
            py::buffer_info info = out.request(true);
            cfloat* dst = static_cast<cfloat*>(info.ptr);
            const size_t want = static_cast<size_t>(info.size);
            size_t got = 0;
            uint64_t first = 0;
            {
                py::gil_scoped_release release;
                got = r.use([&](ShmRing& ring) { return ring.read(dst, want, pos, &first); });
            }
            return py::make_tuple(got, first);
        }, py::arg("out"), py::arg("pos"),
           "Reader: fill `out` with up to len(out) samples from stream index `pos`; returns (count, index of the first). "
           "The index is past `pos` when the reader was lapped or was in a gap; with count 0 it is where to continue.")
        .def("release", &PyShmRing::release, "Let go of the buffer (before the segment is closed).");
}
