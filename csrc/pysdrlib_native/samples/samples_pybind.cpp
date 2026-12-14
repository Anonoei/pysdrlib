// pysdrlib.base.lib._samples: the sample conversion and the sample ring, in C++, for pysdrlib.base.convert
// and pysdrlib.base.buffer. The devices' receive path (include/hardware_rx.hpp) runs the same code, so what
// Python converts and buffers is exactly what a driver thread does.
#include <pybind11/numpy.h>
#include <pybind11/pybind11.h>

#include <atomic>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <array>
#include <string>
#include <vector>

#include "air/mix.hpp"
#include "dsp/ddc.hpp"
#include "dsp/fft_batch.hpp"
#include "hardware_convert.hpp"
#include "hardware_pybind.hpp"
#include "hardware_ring.hpp"
#include "hardware_shm.hpp"

namespace py = pybind11;
using namespace hw;

namespace {

// A ShmRing over a buffer the caller maps (a multiprocessing.shared_memory segment): it keeps the buffer exported until
// release(), so the owner must release() before it closes the segment. release() may come while other threads are in a
// call (a device closed while one is being read): it waits for them, and later calls raise ValueError.
class PyShmRing {
public:
    PyShmRing(py::buffer buf, py::object capacity, uint64_t stream_id)
        : info_(std::make_unique<py::buffer_info>(buf.request(true))) {
        const size_t size = contiguous_bytes(*info_).second;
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

// The build `level` names ("generic", "avx2", "avx512"), or the process's (None)
const air::Kernels& air_kernels(const py::object& level) {
    if (level.is_none()) return air::kernels();
    const std::string name = level.cast<std::string>();
    for (const hw::Simd l : {hw::Simd::generic, hw::Simd::avx2, hw::Simd::avx512})
        if (name == hw::simd_name(l)) return air::kernels(l);
    throw std::invalid_argument("air level is generic, avx2 or avx512, not " + name);
}

// pysdrlib's FFT (include/pysdrlib/fft), for its tests: the DDC and programs that compile it are what use it
template <class T>
py::array_t<std::complex<T>> fft_one(py::array_t<std::complex<T>, py::array::c_style> x, bool inverse, double scale) {
    const long long n = x.size();
    const pysdrlib::fft::Plan<T> plan(n);
    py::array_t<std::complex<T>> out(n);
    std::vector<T> work(static_cast<size_t>(4 * n));
    pysdrlib::fft::transform(hw::dsp::fft_kernels(), plan, reinterpret_cast<const T*>(x.data()), inverse,
                             static_cast<T>(scale), work.data(), reinterpret_cast<T*>(out.mutable_data()));
    return out;
}

template <class T>
py::array_t<std::complex<T>> fft_of_real(py::array_t<T, py::array::c_style> x, double scale) {
    const long long n = x.size();
    const pysdrlib::fft::RealPlan<T> plan(n);
    py::array_t<std::complex<T>> out(n / 2 + 1);
    std::vector<T> work(static_cast<size_t>(3 * n));
    pysdrlib::fft::transform_real(hw::dsp::fft_kernels(), plan, x.data(), static_cast<T>(scale), work.data(),
                                  reinterpret_cast<T*>(out.mutable_data()));
    return out;
}

// pysdrlib.fft's loops (include/dsp/fft_batch.hpp), with the GIL released for them. Arrays are 2-D, a row a transform: the
// Python side shapes them
template <class T> using Complex2 = py::array_t<std::complex<T>, py::array::c_style>;
template <class T> using Real2 = py::array_t<T, py::array::c_style>;

void need_shape(bool ok, const char* what) {
    if (!ok) throw py::value_error(what);
}

// A call's own cap on the vector level: "generic", "avx2", "avx512", or None (the process's)
hw::Simd simd_of(const py::object& level) {
    if (level.is_none()) return hw::Simd::avx512;
    const std::string name = level.cast<std::string>();
    for (const hw::Simd l : {hw::Simd::generic, hw::Simd::avx2, hw::Simd::avx512})
        if (name == hw::simd_name(l)) return l;
    throw py::value_error("simd is generic, avx2 or avx512, not " + name);
}

template <class T>
void fft_rows(Complex2<T> x, Complex2<T> out, bool inverse, double scale, int threads, py::object simd) {
    need_shape(x.ndim() == 2 && out.ndim() == 2 && x.shape(0) == out.shape(0) && x.shape(1) == out.shape(1), "x and out are rows x n, alike");
    const long long rows = x.shape(0), n = x.shape(1);
    const T* in = reinterpret_cast<const T*>(x.data());
    T* o = reinterpret_cast<T*>(out.mutable_data());
    const hw::SimdCap cap(simd_of(simd));
    py::gil_scoped_release release;
    hw::dsp::fftbatch::complex_rows<T>(in, o, rows, n, inverse, static_cast<T>(scale), threads);
}

template <class T>
void rfft_rows(Real2<T> x, Complex2<T> out, double scale, int threads, py::object simd) {
    need_shape(x.ndim() == 2 && out.ndim() == 2 && x.shape(0) == out.shape(0) && out.shape(1) == x.shape(1) / 2 + 1, "x is rows x n, out rows x n/2 + 1");
    const long long rows = x.shape(0), n = x.shape(1);
    const T* in = x.data();
    T* o = reinterpret_cast<T*>(out.mutable_data());
    const hw::SimdCap cap(simd_of(simd));
    py::gil_scoped_release release;
    hw::dsp::fftbatch::real_rows<T>(in, o, rows, n, static_cast<T>(scale), threads);
}

template <class T>
void irfft_rows(Complex2<T> x, Real2<T> out, double scale, int threads, py::object simd) {
    need_shape(x.ndim() == 2 && out.ndim() == 2 && x.shape(0) == out.shape(0) && x.shape(1) == out.shape(1) / 2 + 1, "x is rows x n/2 + 1, out rows x n");
    const long long rows = x.shape(0), n = out.shape(1);
    const T* in = reinterpret_cast<const T*>(x.data());
    T* o = out.mutable_data();
    const hw::SimdCap cap(simd_of(simd));
    py::gil_scoped_release release;
    hw::dsp::fftbatch::inverse_real_rows<T>(in, o, rows, n, static_cast<T>(scale), threads);
}

// Frames `n` points long, `hop` apart, of a 1-D block: `window` is n numbers, or None
template <class T>
const T* frame_window(const py::object& window, long long n, std::vector<T>& keep) {
    if (window.is_none()) return nullptr;
    auto w = py::array_t<T, py::array::c_style | py::array::forcecast>::ensure(window);
    need_shape(w && w.ndim() == 1 && w.shape(0) == n, "window is n numbers");
    keep.assign(w.data(), w.data() + n);
    return keep.data();
}
void check_frames(long long length, long long frames, long long n, long long hop) {
    need_shape(n > 0 && hop > 0 && frames >= 0, "n and hop are positive");
    need_shape(frames == 0 || (frames - 1) * hop + n <= length, "the frames run past the end of x");
}

template <class T>
void frames_complex(py::array_t<std::complex<T>, py::array::c_style> x, long long n, long long hop, long long frames,
                    py::object window, bool shift, double scale, Complex2<T> out, int threads, py::object simd) {
    check_frames(x.size(), frames, n, hop);
    need_shape(out.size() == frames * n, "out is frames x n");
    std::vector<T> keep;
    const T* taper = frame_window<T>(window, n, keep);
    const T* in = reinterpret_cast<const T*>(x.data());
    T* o = reinterpret_cast<T*>(out.mutable_data());
    const hw::SimdCap cap(simd_of(simd));
    py::gil_scoped_release release;
    hw::dsp::fftbatch::framed<T>(in, frames, n, hop, taper, shift, hw::dsp::fftbatch::Frames::complex, static_cast<T>(scale), o, threads);
}

// total: the powers added over the frames (n numbers), else one row each
template <class T>
void frames_power(py::array_t<std::complex<T>, py::array::c_style> x, long long n, long long hop, long long frames,
                  py::object window, bool shift, bool total, double scale, py::array_t<T, py::array::c_style> out, int threads, py::object simd) {
    check_frames(x.size(), frames, n, hop);
    need_shape(out.size() == (total ? n : frames * n), "out is frames x n (n for the total)");
    std::vector<T> keep;
    const T* taper = frame_window<T>(window, n, keep);
    const T* in = reinterpret_cast<const T*>(x.data());
    T* o = out.mutable_data();
    const hw::SimdCap cap(simd_of(simd));
    py::gil_scoped_release release;
    hw::dsp::fftbatch::framed<T>(in, frames, n, hop, taper, shift,
                                 total ? hw::dsp::fftbatch::Frames::sum : hw::dsp::fftbatch::Frames::power,
                                 static_cast<T>(scale), o, threads);
}

PYBIND11_MODULE(_samples, m) {
    m.doc() = "Sample conversion and ring buffer (pybind11)";

    m.def("_fft", &fft_one<float>, py::arg("x").noconvert(), py::arg("inverse") = false, py::arg("scale") = 1.0);
    m.def("_fft", &fft_one<double>, py::arg("x").noconvert(), py::arg("inverse") = false, py::arg("scale") = 1.0);
    m.def("fft_fits", &pysdrlib::fft::fits, py::arg("n"));
    m.def("_rfft", &fft_of_real<float>, py::arg("x").noconvert(), py::arg("scale") = 1.0);
    m.def("_rfft", &fft_of_real<double>, py::arg("x").noconvert(), py::arg("scale") = 1.0);
    m.def("fft_level", [](const py::object& simd) { const hw::SimdCap cap(simd_of(simd)); return std::string(hw::simd_name(hw::simd_level())); },
          py::arg("simd") = py::none(), "The vector level a call with this `simd=` runs the transforms at (for tests)");
    m.def("fft_rows", &fft_rows<float>, py::arg("x").noconvert(), py::arg("out").noconvert(), py::arg("inverse"), py::arg("scale"), py::arg("threads"), py::arg("simd") = py::none());
    m.def("fft_rows", &fft_rows<double>, py::arg("x").noconvert(), py::arg("out").noconvert(), py::arg("inverse"), py::arg("scale"), py::arg("threads"), py::arg("simd") = py::none());
    m.def("rfft_rows", &rfft_rows<float>, py::arg("x").noconvert(), py::arg("out").noconvert(), py::arg("scale"), py::arg("threads"), py::arg("simd") = py::none());
    m.def("rfft_rows", &rfft_rows<double>, py::arg("x").noconvert(), py::arg("out").noconvert(), py::arg("scale"), py::arg("threads"), py::arg("simd") = py::none());
    m.def("irfft_rows", &irfft_rows<float>, py::arg("x").noconvert(), py::arg("out").noconvert(), py::arg("scale"), py::arg("threads"), py::arg("simd") = py::none());
    m.def("irfft_rows", &irfft_rows<double>, py::arg("x").noconvert(), py::arg("out").noconvert(), py::arg("scale"), py::arg("threads"), py::arg("simd") = py::none());
    m.def("frames_complex", &frames_complex<float>, py::arg("x").noconvert(), py::arg("n"), py::arg("hop"), py::arg("frames"), py::arg("window"), py::arg("shift"), py::arg("scale"), py::arg("out").noconvert(), py::arg("threads"), py::arg("simd") = py::none());
    m.def("frames_complex", &frames_complex<double>, py::arg("x").noconvert(), py::arg("n"), py::arg("hop"), py::arg("frames"), py::arg("window"), py::arg("shift"), py::arg("scale"), py::arg("out").noconvert(), py::arg("threads"), py::arg("simd") = py::none());
    m.def("frames_power", &frames_power<float>, py::arg("x").noconvert(), py::arg("n"), py::arg("hop"), py::arg("frames"), py::arg("window"), py::arg("shift"), py::arg("total"), py::arg("scale"), py::arg("out").noconvert(), py::arg("threads"), py::arg("simd") = py::none());
    m.def("frames_power", &frames_power<double>, py::arg("x").noconvert(), py::arg("n"), py::arg("hop"), py::arg("frames"), py::arg("window"), py::arg("shift"), py::arg("total"), py::arg("scale"), py::arg("out").noconvert(), py::arg("threads"), py::arg("simd") = py::none());

    // The queues (channels of one stream) a device has in each direction (HardwareDevice)
    m.attr("MAX_RX_SLOTS") = NullDevice::MAX_RX_SLOTS;
    m.attr("MAX_TX_SLOTS") = NullDevice::MAX_TX_SLOTS;

    hw::bind_device<NullDevice>(m, "NullDevice")
        .def("set_format", [](NullDevice& d, const std::string& kind, int bits, int storage, bool packed) {
            d.set_format(make_format(kind, bits, storage, packed, false));
        }, "The layout of the raw samples `dispatch_rx` is given (default int8), before the first set_rx_buffer");

    // What a receiver in an air hears of one transmitter (air/mix.hpp), with the GIL released for the sample loops
    m.def("air_range", [](py::array_t<double, py::array::c_style | py::array::forcecast> params, int64_t n) {
        if (params.size() != air::COUNT) throw std::invalid_argument("air_range: params is " + std::to_string(air::COUNT) + " numbers");
        double lo, hi;
        bool delayed;
        air::range(params.data(), n, lo, hi, delayed);
        return py::make_tuple(lo, hi, delayed);
    }, py::arg("params"), py::arg("n"),
       "(least, greatest stream index, whether any is delayed) of n samples of what a receiver hears of a transmitter");
    m.def("air_mix", [](py::array_t<cfloat, py::array::c_style> out, py::array_t<cfloat, py::array::c_style | py::array::forcecast> buf,
                        int64_t k0, py::array_t<double, py::array::c_style | py::array::forcecast> params, bool nearest, py::object level) {
        if (params.size() != air::COUNT) throw std::invalid_argument("air_mix: params is " + std::to_string(air::COUNT) + " numbers");
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        const cfloat* b = buf.data();
        const int64_t len = int64_t(buf.size());
        const double* p = params.data();
        py::gil_scoped_release release;
        k.mix(o, n, b, len, k0, p, nearest);
    }, py::arg("out").noconvert(), py::arg("buf"), py::arg("k0"), py::arg("params"), py::arg("nearest") = false, py::arg("level") = py::none(),
       "out += what a receiver hears of a transmitter's stream `buf` (its first sample is stream index k0); `level`: a build to "
       "run (\"generic\", \"avx2\", \"avx512\"; default: the widest this CPU has, PYSDRLIB_SIMD caps it)");
    m.def("air_rotate", [](py::array_t<cfloat, py::array::c_style> out, double cyc0, double freq, double rate, double fs, py::object level) {
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        py::gil_scoped_release release;
        k.rotate(o, n, cyc0, freq, rate, fs);
    }, py::arg("out").noconvert(), py::arg("cyc0"), py::arg("freq"), py::arg("rate"), py::arg("fs"), py::arg("level") = py::none(),
       "out *= exp(2 pi i (cyc0 + freq s + rate s^2 / 2)), s = k / fs, in place");
    m.def("tone_add", [](py::array_t<cfloat, py::array::c_style> out, double first, double cycles, float amp, py::object level) {
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        py::gil_scoped_release release;
        k.tone_add(o, n, first, cycles, amp);
    }, py::arg("out").noconvert(), py::arg("first"), py::arg("cycles"), py::arg("amp") = 1.0f, py::arg("level") = py::none(),
       "out[k] += amp exp(2 pi i cycles (first + k)), the phase wrapped to a cycle in float64");
    m.def("noise_add", [](py::array_t<cfloat, py::array::c_style> out, std::array<uint32_t, 4> key, uint64_t counter, float sigma,
                          py::object level) {
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        py::gil_scoped_release release;
        k.noise_add(o, n, key.data(), counter, sigma);
    }, py::arg("out").noconvert(), py::arg("key"), py::arg("counter"), py::arg("sigma"), py::arg("level") = py::none(),
       "out[k] += sigma (a + ib), a and b standard normal and a function of (key, counter + k) alone: any block size, "
       "build or thread gives the same noise. key: four 32-bit words");
    m.def("phase_walk", [](py::array_t<cfloat, py::array::c_style> out, double theta0, double step, std::array<uint32_t, 4> key,
                           uint64_t counter, py::object level) {
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        py::gil_scoped_release release;
        return k.phase_walk(o, n, theta0, step, key.data(), counter);
    }, py::arg("out").noconvert(), py::arg("theta0"), py::arg("step"), py::arg("key"), py::arg("counter"), py::arg("level") = py::none(),
       "out *= exp(i theta), theta a running sum of step * standard normals from theta0 (noise as noise_add's); "
       "returns the phase at the end, in [0, 2 pi)");
    m.def("receiver_flaws", [](py::array_t<cfloat, py::array::c_style> out, py::array_t<cfloat, py::array::c_style | py::array::forcecast> x,
                               cfloat scale, py::object leak, float a2, float oip3, py::object dc, py::object level) {
        if (x.size() != out.size()) throw std::invalid_argument("receiver_flaws: out and x are one size");
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        const cfloat* in = x.data();
        const bool has_leak = !leak.is_none(), has_dc = !dc.is_none();
        const float lk = has_leak ? leak.cast<float>() : 0.0f;
        const cfloat d = has_dc ? dc.cast<cfloat>() : cfloat(0.0f, 0.0f);
        py::gil_scoped_release release;
        k.flaws(o, in, n, scale, has_leak, lk, a2, oip3, has_dc, d);
    }, py::arg("out").noconvert(), py::arg("x"), py::arg("scale"), py::arg("leak") = py::none(), py::arg("a2") = 0.0f, py::arg("oip3") = 0.0f,
       py::arg("dc") = py::none(), py::arg("level") = py::none(),
       "out = x scale, + leak (real), compressed (a2 = a^2 of the 1 dB point, 0: not), minus its third order (oip3 as a power "
       "ratio, 0: not), + dc: a receiver's flaws in one pass");
    m.def("clip_unit", [](py::array_t<cfloat, py::array::c_style> out, py::object level) {
        const air::Kernels& k = air_kernels(level);
        const int64_t n = int64_t(out.size());
        cfloat* o = out.mutable_data();
        py::gil_scoped_release release;
        k.clip(o, n);
    }, py::arg("out").noconvert(), py::arg("level") = py::none(), "I and Q limited to +-1 in place (an ADC's range)");
    m.def("air_simd", [] { return std::string(air::kernel_name(air::kernels())); },
          "The build of the air's mixing loops this process runs: \"avx512\", \"avx2\" or \"generic\"");
    m.def("air_levels", [] {
        std::vector<std::string> names;
        for (const hw::Simd l : {hw::Simd::generic, hw::Simd::avx2, hw::Simd::avx512})
            if (std::string(air::kernel_name(air::kernels(l))) == hw::simd_name(l)) names.push_back(hw::simd_name(l));
        return names;
    }, "The builds of the air's mixing loops this CPU can run, narrowest first");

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
                       py::object valid, py::object simd) {
        const hw::SimdCap cap(simd_of(simd));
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
       py::arg("big_endian") = false, py::arg("valid") = py::none(), py::arg("simd") = py::none());

    // `decode` into a complex64 array of the caller's: as many samples as both hold; returns how many
    m.def("decode_into", [](py::buffer raw, py::array_t<cfloat, py::array::c_style> out, const std::string& kind, int bits,
                            int storage, bool packed, bool big_endian, py::object simd) {
        const hw::SimdCap cap(simd_of(simd));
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
    }, py::arg("raw"), py::arg("out").noconvert(), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("packed") = false,
       py::arg("big_endian") = false, py::arg("simd") = py::none());

    // complex64 -> raw bytes (uint8) in that layout, rounded to the nearest value and clamped to its range
    m.def("encode", [](py::array_t<cfloat, py::array::c_style | py::array::forcecast> iq, const std::string& kind, int bits,
                       int storage, bool packed, bool big_endian, py::object simd) {
        const hw::SimdCap cap(simd_of(simd));
        const SampleFormat f = make_format(kind, bits, storage, packed, big_endian);
        const size_t count = static_cast<size_t>(iq.size());
        py::array_t<unsigned char> out(count * f.bytes_per_sample());
        if (count) {
            py::gil_scoped_release release;
            encode_samples(f, iq.data(), count, out.mutable_data());
        }
        return out;
    }, py::arg("iq"), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("packed") = false,
       py::arg("big_endian") = false, py::arg("simd") = py::none());

    m.def("outside", [](py::array_t<cfloat, py::array::c_style | py::array::forcecast> iq, const std::string& kind, int bits,
                        int storage, py::object simd) {
        const hw::SimdCap cap(simd_of(simd));
        const SampleFormat f = make_format(kind, bits, storage, false, false);
        const size_t count = static_cast<size_t>(iq.size());
        py::gil_scoped_release release;
        return outside_samples(f, iq.data(), count);
    }, py::arg("iq"), py::arg("kind"), py::arg("bits"), py::arg("storage"), py::arg("simd") = py::none(),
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
    // The calls release the GIL for the work, so each takes the object's lock (without the GIL: never both waited for)
    struct PyDdc {
        PyDdc(double in_rate, double out_rate, bool real, double pass, double atten_db)
            : ddc(in_rate, out_rate, real, pass, atten_db) {}
        Ddc ddc;
        std::mutex m;
    };
    const auto locked = [](PyDdc& d, auto&& f) {
        py::gil_scoped_release release;
        std::lock_guard<std::mutex> lock(d.m);
        return f(d.ddc);
    };
    py::class_<PyDdc>(m, "Ddc", "pysdrlib's digital down-converter (csrc/pysdrlib_native/include/dsp/ddc.hpp): any rate out, exact.")
        .def(py::init<double, double, bool, double, double>(), py::arg("in_rate"), py::arg("out_rate"), py::arg("real") = false,
             py::arg("pass_") = 0.4, py::arg("atten_db") = 100.0)
        .def_property_readonly("in_rate", [](const PyDdc& d) { return d.ddc.in_rate(); })   // (these three never change)
        .def_property_readonly("out_rate", [](const PyDdc& d) { return d.ddc.out_rate(); })
        .def_property_readonly("real", [](const PyDdc& d) { return d.ddc.real(); })
        .def_property_readonly("delay", [](const PyDdc& d) { return d.ddc.delay(); })
        .def_property_readonly("pending", [locked](PyDdc& d) { return locked(d, [](Ddc& x) { return x.pending(); }); })
        .def_property_readonly("fft_sizes", [](const PyDdc& d) {
            py::list sizes;
            for (size_t k = 0; k < d.ddc.stages(); k++) sizes.append(d.ddc.fft_size(k));
            return sizes;
        })
        .def_property("shift", [locked](PyDdc& d) { return locked(d, [](Ddc& x) { return x.shift(); }); },
                      [locked](PyDdc& d, double hz) { locked(d, [hz](Ddc& x) { x.set_shift(hz); }); })
        .def("process", [locked](PyDdc& d, py::array samples) {
            std::vector<cfloat> out;
            if (d.ddc.real()) {
                auto in = py::array_t<float, py::array::c_style | py::array::forcecast>::ensure(samples);
                if (!in) throw py::type_error("real input: float32 samples");
                const float* src = in.data();
                const size_t n = static_cast<size_t>(in.size());
                locked(d, [&](Ddc& x) { x.process(src, n, out); });
            } else {
                auto in = py::array_t<cfloat, py::array::c_style | py::array::forcecast>::ensure(samples);
                if (!in) throw py::type_error("complex input: complex64 samples");
                const float* src = reinterpret_cast<const float*>(in.data());
                const size_t n = static_cast<size_t>(in.size());
                locked(d, [&](Ddc& x) { x.process(src, n, out); });
            }
            py::array_t<cfloat> result(out.size());
            if (!out.empty()) std::memcpy(result.mutable_data(), out.data(), out.size() * sizeof(cfloat));
            return result;
        }, py::arg("samples"))
        .def("skip", [locked](PyDdc& d, uint64_t count) { return locked(d, [count](Ddc& x) { return x.skip(count); }); },
             py::arg("count"))
        .def("reset", [locked](PyDdc& d) { locked(d, [](Ddc& x) { x.reset(); }); });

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
        }, py::arg("out").noconvert(), py::arg("pos"),
           "Reader: fill `out` with up to len(out) samples from stream index `pos`; returns (count, index of the first). "
           "The index is past `pos` when the reader was lapped or was in a gap; with count 0 it is where to continue.")
        .def("release", &PyShmRing::release, "Let go of the buffer (before the segment is closed).");
}
