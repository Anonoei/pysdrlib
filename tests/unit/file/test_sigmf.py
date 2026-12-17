"""SigMF recordings: FileSink writes them, File reads them"""
import datetime
import json
import math
import os

import numpy as np
import pytest

import pysdrlib
from pysdrlib import File, FileSink, Formats
from pysdrlib.base import io as base_io
from pysdrlib.base import settings
from pysdrlib.base.stream import Event, RxMeta
from pysdrlib.file import sigmf


def tone(n, scale=0.5):
    return (scale * np.exp(2j * np.pi * np.arange(n) / 16)).astype(np.complex64)

def meta_of(path):
    return json.loads(sigmf.paths(path)[1].read_text())

class TestFormats:
    def test_datatypes(self):
        assert Formats.cf32.sigmf == "cf32_le"
        assert Formats.ci8.sigmf == "ci8"
        assert Formats.cu8.sigmf == "cu8"
        assert Formats.i16.sigmf == "ri16_le"
        assert Formats.ci4.sigmf is None and Formats.cf16.sigmf is None and Formats.i8o.sigmf is None

    def test_get_takes_sigmf_names(self):
        assert Formats.get("cf32_le") is Formats.cf32
        assert Formats.get("cu8") is Formats.cu8
        assert Formats.get("ci16_le") is Formats.ci16
        assert Formats.get(Formats.cf64) is Formats.cf64
        assert Formats.get("ci16_be") is Formats.ci16_be and Formats.ci16_be.sigmf == "ci16_be"
        assert Formats.get("rf32_be") is Formats.f32_be and Formats.get("cu16_be") is Formats.cu16_be
        assert Formats.get("cu32") is Formats.cu32 and Formats.get("cu32_be") is Formats.cu32_be
        with pytest.raises(KeyError, match="unknown format"):
            Formats.get("ci8_be")

    def test_every_sigmf_format_round_trips(self):
        for fmt in Formats:
            if fmt.sigmf:
                assert Formats.get(fmt.sigmf) is fmt

class TestWrite:
    def test_paths(self, tmp_path):
        for name in ("rec.sigmf", "rec.sigmf-data", "rec.sigmf-meta", "rec"):
            assert sigmf.paths(tmp_path / name) == (tmp_path / "rec.sigmf-data", tmp_path / "rec.sigmf-meta")

    def test_recording_and_its_metadata(self, tmp_path):
        x = tone(1000)
        with FileSink(tmp_path / "rec.sigmf", "ci16", rate=2e6, freq=100e6, hw="HackRF One", clip=True, scale=False) as out:
            out.write(x * 32767)
        assert (tmp_path / "rec.sigmf-data").stat().st_size == 1000 * 4
        doc = meta_of(tmp_path / "rec.sigmf")
        g = doc["global"]
        assert g["core:datatype"] == "ci16_le" and g["core:sample_rate"] == 2e6 and g["core:hw"] == "HackRF One"
        assert g["core:version"] == sigmf.VERSION and g["core:recorder"].startswith("pysdrlib")
        assert doc["captures"][0]["core:sample_start"] == 0 and doc["captures"][0]["core:frequency"] == 100e6
        assert doc["captures"][0]["core:datetime"].endswith("Z")
        assert doc["annotations"] == []

    def test_sigmf_true_with_another_name(self, tmp_path):
        with FileSink(tmp_path / "rec", "cf32", sigmf=True, rate=1e6, scale=False) as out:
            out.write(tone(10))
        assert (tmp_path / "rec.sigmf-data").is_file() and (tmp_path / "rec.sigmf-meta").is_file()

    def test_the_metadata_is_there_while_recording(self, tmp_path):
        out = FileSink(tmp_path / "rec.sigmf", "cf32", rate=1e6, open=True, scale=False)
        assert meta_of(tmp_path / "rec.sigmf")["global"]["core:datatype"] == "cf32_le"
        out.write(tone(10))
        out.retune(5e6)
        out.write(tone(10))
        out.flush()
        assert len(meta_of(tmp_path / "rec.sigmf")["captures"]) == 2
        out.close()

    def test_retunes_are_captures(self, tmp_path):
        with FileSink(tmp_path / "rec.sigmf", "cf32", rate=1e6, freq=100e6, scale=False) as out:
            out.write(tone(100))
            out.retune(100e6)   # the same frequency: no new capture
            out.retune(101e6)
            out.retune(102e6)   # before any sample at 101 MHz: replaces it
            out.write(tone(100))
            out.retune(103e6)   # nothing written after it: not recorded
        caps = meta_of(tmp_path / "rec.sigmf")["captures"]
        assert [(c["core:sample_start"], c["core:frequency"]) for c in caps] == [(0, 100e6), (100, 102e6)]

    def test_device_metadata(self, tmp_path):
        """RxMeta gives the rate and frequency, retunes inside a block, and samples lost or skipped"""
        blocks = [
            RxMeta(index=0, count=100, freq=100e6, rate=2e6),
            RxMeta(index=100, count=100, freq=100e6, rate=2e6, events=(Event(40, "freq", 101e6),)),
            RxMeta(index=250, count=100, freq=101e6, rate=2e6),                 # 50 lost (or flushed) between
            RxMeta(index=350, count=100, freq=101e6, rate=2e6, gaps=((30, 7),)),   # 7 lost inside
        ]
        with FileSink(tmp_path / "rec.sigmf", "cf32", scale=False) as out:
            for m in blocks:
                out.write(tone(100), meta=m)
        doc = meta_of(tmp_path / "rec.sigmf")
        assert doc["global"]["core:sample_rate"] == 2e6
        assert [(c["core:sample_start"], c["core:frequency"]) for c in doc["captures"]] == [(0, 100e6), (140, 101e6)]
        assert [a["core:sample_start"] for a in doc["annotations"]] == [200, 330]
        assert "50 samples" in doc["annotations"][0]["core:comment"]

    def test_a_real_device(self, tmp_path):
        sdr = pysdrlib.open("sim")
        sdr.initialize(freq=100e6, rate=1e6)
        with sdr.stream(4096, meta=True, timeout=2) as s, FileSink(tmp_path / "rec.sigmf", "cf32", hw=sdr.NAME, scale=False) as out:
            for k, (x, m) in zip(range(4), s):
                out.write(x, meta=m)
                if k == 1:
                    sdr.set_rx_freq(105e6, flush=True)
        sdr.close()
        f = File(tmp_path / "rec", scale=False)
        assert f.rate == 1e6 and f.freq == 100e6 and f.max_samp == 4 * 4096
        assert f.meta.freq_at(4 * 4096 - 1) == 105e6

    def test_formats_sigmf_cannot_describe(self, tmp_path):
        with pytest.raises(ValueError, match="no datatype"):
            FileSink(tmp_path / "x.sigmf", "ci4", scale=False)
        with pytest.raises(ValueError, match="append"):
            FileSink(tmp_path / "x.sigmf", "cf32", append=True, scale=False)

class TestRead:
    def test_round_trip(self, tmp_path):
        x = (tone(500) * 127).round()
        with FileSink(tmp_path / "rec.sigmf", "ci8", rate=1e6, freq=433.92e6, scale=False) as out:
            out.write(x)
        for name in ("rec", "rec.sigmf", "rec.sigmf-meta", "rec.sigmf-data"):
            with File(tmp_path / name, scale=False) as f:
                assert f.fmt is Formats.ci8 and f.rate == 1e6 and f.freq == 433.92e6
                assert np.array_equal(f.read(500), x)

    def test_written_by_another_program(self, tmp_path):
        """cu8 (rtl_sdr), captures out of order, extra fields"""
        raw = np.array([127, 128, 255, 0] * 10, np.uint8)
        (tmp_path / "rtl.sigmf-data").write_bytes(raw.tobytes())
        (tmp_path / "rtl.sigmf-meta").write_text(json.dumps({
            "global": {"core:datatype": "cu8", "core:sample_rate": 2.4e6, "core:version": "1.0.0", "x:other": 1},
            "captures": [{"core:sample_start": 10, "core:frequency": 2e6}, {"core:sample_start": 0, "core:frequency": 1e6}],
            "annotations": [{"core:sample_start": 3, "core:label": "burst"}],
        }))
        f = File(tmp_path / "rtl.sigmf", scale=True)
        assert f.fmt is Formats.cu8 and f.max_samp == 20
        assert f.meta.captures == [(0, 1e6), (10, 2e6)]
        assert f.meta.freq_at(9) == 1e6 and f.meta.freq_at(10) == 2e6
        assert f.meta.annotations[0]["core:label"] == "burst" and f.meta.raw["global"]["x:other"] == 1
        with f:
            assert np.allclose(f.read(2), [-0.5 / 127.5 + 0.5j / 127.5, 1 - 1j], atol=1e-6)

    def test_a_format_given_wins(self, tmp_path):
        with FileSink(tmp_path / "rec.sigmf", "ci16", rate=1e6, scale=False) as out:
            out.write(np.zeros(8, np.complex64))
        assert File(tmp_path / "rec.sigmf", "ci8", scale=False).max_samp == 16

    def test_unreadable_recordings(self, tmp_path):
        (tmp_path / "a.sigmf-data").write_bytes(b"")
        (tmp_path / "a.sigmf-meta").write_text(json.dumps({"global": {"core:datatype": "ci64_le"}}))
        with pytest.raises(ValueError, match="not supported"):
            File(tmp_path / "a.sigmf", scale=False)
        (tmp_path / "a.sigmf-meta").write_text(json.dumps({"global": {"core:datatype": "cf32_le", "core:num_channels": 2}}))
        with pytest.raises(ValueError, match="channels"):
            File(tmp_path / "a.sigmf", scale=False)

    def test_a_raw_file_still_needs_its_format(self, tmp_path):
        (tmp_path / "x.bin").write_bytes(b"\0" * 8)
        assert File(tmp_path / "x.bin", "cf32", scale=False).meta is None
        with pytest.raises(ValueError, match="fmt"):
            File(tmp_path / "x.bin", scale=False)   # (".cfile" would name its format)


def test_big_endian_recordings(tmp_path):
    x = (tone(300) * 30000).round()
    with FileSink(tmp_path / "be.sigmf", "ci16_be", rate=1e6, scale=False) as out:
        out.write(x)
    assert meta_of(tmp_path / "be.sigmf")["global"]["core:datatype"] == "ci16_be"
    raw = np.fromfile(tmp_path / "be.sigmf-data", ">i2")
    assert np.array_equal(raw[0::2], x.real) and np.array_equal(raw[1::2], x.imag)
    with File(tmp_path / "be", scale=False) as f:
        assert f.fmt is Formats.ci16_be and np.array_equal(f.read(300), x)


class TestRxContext:
    """How a channel receives (Device.get_rx_context) travels with a recording as pysdrlib:rx"""

    @staticmethod
    def lnb():
        from pysdrlib.base import caps
        return caps.Chain(lo=5.15e9, invert=True, name="C-band LNB")

    def test_a_device_says_its_chain_and_reference(self):
        d = pysdrlib.device("sim", realtime=False)
        d.open()
        try:
            d.set_chains([self.lnb()])
            d.initialize(freq=3.9e9, rate=1e6)
            d.set_freq_correction(12.5)
            c = d.get_rx_context()
            assert c.freq == 3.9e9 and c.rate == 1e6 and c.inverted and c.chain.lo == 5.15e9 and c.ppm == 12.5
            assert c.chain.to_if(c.freq) == 1.25e9 # the radio tunes the IF
            d.set_chains(None)
            assert not d.get_rx_context().inverted and d.get_rx_context().chain is None
        finally:
            d.close()

    def test_the_context_travels_with_the_recording(self, tmp_path):
        ctx = pysdrlib.RxContext(freq=3.9e9, rate=1e6, chain=self.lnb(), ppm=14.8, clock_source="external",
                                 gains={"LNA": 20}, port="RX2", hw="X310 31BE973")
        with FileSink(tmp_path / "rec.sigmf", "cf32", context=ctx, scale=False) as s:
            s.write(tone(100))
        m = sigmf.read(tmp_path / "rec.sigmf")
        assert m.context == ctx and m.rate == 1e6 and m.freq == 3.9e9 # (rate and freq from the context)
        g = meta_of(tmp_path / "rec.sigmf")["global"]
        assert {"name": "pysdrlib", "version": sigmf.EXTENSION_VERSION, "optional": True} in g["core:extensions"]
        assert g["core:hw"] == "X310 31BE973"
        assert File(tmp_path / "rec.sigmf", scale=False).meta.context.inverted
        from pysdrlib._cli.play import describe
        with File(tmp_path / "rec.sigmf", scale=False) as f:
            line = next(l for l in describe(f, 1e6) if "received" in l)
        assert "C-band LNB (LO 5.15 GHz, inverted)" in line and "port RX2" in line and "+14.8 ppm" in line

    def test_the_chains_gain_pointing_and_notes_travel_too(self, tmp_path):
        from pysdrlib.base.caps import Chain
        chain = Chain(gain_db=[[10e9, 52], [12e9, 48]], azimuth=140, elevation=35, height=6, notes="dish")
        ctx = pysdrlib.RxContext(freq=11e9, rate=1e6, chain=chain, level_offset=-40)
        with FileSink(tmp_path / "rec.sigmf", "cf32", context=ctx, scale=False) as s:
            s.write(tone(100))
        got = sigmf.read(tmp_path / "rec.sigmf").context
        assert got.chain == chain and got.antenna_level_offset == -90

    def test_numpy_numbers_in_the_context_are_written(self, tmp_path):
        # (a gain split across stages, or a frequency given as numpy, is a numpy scalar)
        ctx = pysdrlib.RxContext(freq=np.float32(1e9), rate=np.float64(1e6), ppm=np.float32(1.5),
                                 ppm_accuracy=np.float32(0.25), gains={"LNA": np.float32(10.0), "VGA": np.int64(20)})
        with FileSink(tmp_path / "rec.sigmf", "cf32", context=ctx, scale=False) as s:
            s.write(tone(10))
        c = sigmf.read(tmp_path / "rec.sigmf").context
        assert c.freq == 1e9 and c.gains == {"LNA": 10.0, "VGA": 20.0} and c.ppm_accuracy == 0.25
        sigmf.write(tmp_path / "x.sigmf", "cf32", np.float32(1e6), extra={"core:hw": "x", "y:n": np.int32(3)})
        assert meta_of(tmp_path / "x.sigmf")["global"]["y:n"] == 3

    def test_the_level_calibration_and_feeds_travel_with_each_channel(self, tmp_path):
        """A two-feed capture: two recordings, one per channel, each with its channel's chain (its feed's polarization)
        and level calibration"""
        from pysdrlib._cli.play import describe
        from pysdrlib.base import caps
        feeds = [caps.Chain(lo=9.75e9, channel=k, polarization=p, name=f"LNB {p}") for k, p in enumerate("HV")]
        d = pysdrlib.device("sim", realtime=False, channels=2)
        d.open()
        try:
            d.set_chains(feeds)
            d.initialize(freq=11.7e9, rate=1e6)
            d.set_level_calibration(-72.5, accuracy=0.3, channel=0)
            d.set_level_calibration(-71.0, channel=1)
            d.start_rx(channels=(0, 1))
            x = d.read(4096, channel=(0, 1))
            ctx = [d.get_rx_context(channel=k) for k in (0, 1)]
        finally:
            d.close()
        assert [c.chain.polarization for c in ctx] == ["H", "V"]
        assert (ctx[0].level_offset, ctx[0].level_accuracy, ctx[1].level_offset, ctx[1].level_accuracy) == (-72.5, 0.3, -71.0, None)
        for k in (0, 1):
            with FileSink(tmp_path / f"ch{k}.sigmf", "cf32", context=ctx[k], scale=False) as s:
                s.write(x[k])
            assert sigmf.read(tmp_path / f"ch{k}.sigmf").context == ctx[k]
        with File(tmp_path / "ch0.sigmf", scale=False) as f:
            line = next(l for l in describe(f, 1e6) if "received" in l)
        assert "LNB H (LO 9.75 GHz, H)" in line and "level dBm = dBFS -72.5 +-0.3 dB" in line
        old = pysdrlib.RxContext.from_json({"freq": 1.0, "chain": {"lo": 9.75e9}})   # (a 1.1.0 recording: not said)
        assert old.level_offset is None and old.level_accuracy is None and old.chain.polarization is None

    def test_the_extension_is_declared_once(self, tmp_path):
        ext = {"name": "pysdrlib", "version": "0.9.0", "optional": True}
        sigmf.write(tmp_path / "x.sigmf", "cf32", 1e6, extra={"core:extensions": [ext, {"name": "other", "version": "1"}]},
                    context=pysdrlib.RxContext(freq=1e9))
        names = [e["name"] for e in meta_of(tmp_path / "x.sigmf")["global"]["core:extensions"]]
        assert sorted(names) == ["other", "pysdrlib"]

    def test_a_recording_without_it_says_none(self, tmp_path):
        with FileSink(tmp_path / "plain.sigmf", "cf32", rate=1e6, freq=1e9, scale=False) as s:
            s.write(tone(10))
        assert sigmf.read(tmp_path / "plain.sigmf").context is None

    def test_a_replay_gives_the_recordings_context(self, tmp_path):
        ctx = pysdrlib.RxContext(freq=3.9e9, rate=1e6, chain=self.lnb())
        with FileSink(tmp_path / "rec.sigmf", "cf32", context=ctx, scale=False) as s:
            s.write(tone(4096))
        d = pysdrlib.open("file", path=str(tmp_path / "rec.sigmf"), realtime=False)
        try:
            assert d.get_rx_freq() == 3.9e9   # the recording's, before it plays
            c = d.get_rx_context()
            assert c.inverted and c.chain.lo == 5.15e9 and c.freq == 3.9e9
        finally:
            d.close()

    def test_samples_put_right_after_the_radio_are_not_mirrored(self):
        import dataclasses
        ctx = pysdrlib.RxContext(freq=3.9e9, rate=1e6, chain=self.lnb())
        done = dataclasses.replace(ctx, undone=True)
        assert ctx.inverted and not done.inverted and done.chain.invert # (the chain is what it is)
        assert pysdrlib.RxContext.from_json(done.json()) == done

    def test_how_well_the_reference_and_lo_are_known_travels_too(self, tmp_path):
        from pysdrlib.base import caps
        chain = caps.Chain(lo=9.7503e9, lo_accuracy=2e3, name="measured LNB")
        d = pysdrlib.device("sim", realtime=False)
        d.open()
        try:
            d.set_chains([chain])
            d.initialize(freq=11.7e9, rate=1e6)
            d.set_freq_correction(-14.2, accuracy=0.3)
            assert d.get_freq_correction_accuracy() == 0.3
            ctx = d.get_rx_context()
        finally:
            d.close()
        assert ctx.ppm == -14.2 and ctx.ppm_accuracy == 0.3 and ctx.chain.lo_accuracy == 2e3
        with FileSink(tmp_path / "cal.sigmf", "cf32", context=ctx, scale=False) as s:
            s.write(tone(10))
        back = sigmf.read(tmp_path / "cal.sigmf").context
        assert back == ctx and meta_of(tmp_path / "cal.sigmf")["global"]["core:extensions"][0]["version"] == sigmf.EXTENSION_VERSION
        assert pysdrlib.RxContext.from_json({"freq": 1.0}).ppm_accuracy is None # (a 1.0.0 recording: not known)


class TestSinkAgain:
    def test_reopening_starts_the_recording_over(self, tmp_path):
        out = FileSink(tmp_path / "r.sigmf", clip=True, freq=1e6, scale=False)
        with out:
            out.write(tone(10), meta=RxMeta(index=0, count=10, freq=1e6, rate=1e3, gaps=((5, 3),)))
            out.retune(2e6)
            out.write(np.full(4, np.nan, np.complex64))
            out.write(np.full(4, 1, np.complex64))
        with out:
            assert out.count == 0 and out.clipped == 0
            out.write(tone(3), meta=RxMeta(index=0, count=3, freq=2e6, rate=5e3))
        doc = meta_of(tmp_path / "r.sigmf")
        assert out.count == 3 and doc["annotations"] == [] and doc["global"]["core:sample_rate"] == 5e3
        assert [(c["core:sample_start"], c["core:frequency"]) for c in doc["captures"]] == [(0, 2e6)]
        assert File(tmp_path / "r.sigmf", scale=False).max_samp == 3

    def test_appending_keeps_the_count(self, tmp_path):
        out = FileSink(tmp_path / "r.cf32", append=True, scale=False)
        for _ in range(2):
            with out:
                out.write(tone(3))
        assert out.count == 6

    def test_one_capture_for_one_retune(self, tmp_path):
        with FileSink(tmp_path / "c.sigmf", scale=False) as out:
            out.write(tone(100), meta=RxMeta(index=0, count=100, freq=1e8, rate=1e6, events=(Event(0, "freq", 1e8),)))
            out.write(tone(100), meta=RxMeta(index=100, count=100, freq=1e8, rate=1e6, events=(Event(50, "freq", 2e8),)))
            out.write(tone(100), meta=RxMeta(index=200, count=100, freq=2e8, rate=1e6, events=(Event(0, "freq", 2e8),)))
            out.write(tone(100), meta=RxMeta(index=300, count=100, freq=2e8, rate=1e6, events=(Event(10, "freq", 2e8),)))
            out.write(tone(100), meta=RxMeta(index=400, count=100, freq=3e8, rate=1e6, events=(Event(0, "freq", 3e8),)))
        assert [(c["core:sample_start"], c["core:frequency"]) for c in meta_of(tmp_path / "c.sigmf")["captures"]] == \
            [(0, 1e8), (150, 2e8), (400, 3e8)]


class TestForeignMetadata:
    def write(self, tmp_path, glob, captures, annotations=()):
        np.zeros(3000, np.complex64).tofile(tmp_path / "o.sigmf-data")
        doc = {"global": {"core:datatype": "cf32_le", "core:sample_rate": 1000, **glob}, "captures": captures,
               "annotations": list(annotations)}
        (tmp_path / "o.sigmf-meta").write_text(json.dumps(doc))
        return sigmf.read(tmp_path / "o")

    def test_sample_starts_are_relative_to_core_offset(self, tmp_path):
        m = self.write(tmp_path, {"core:offset": 1_000_000},
                       [{"core:sample_start": 1_000_000, "core:frequency": 1e6},
                        {"core:sample_start": 1_002_000, "core:frequency": 2e6}],
                       [{"core:sample_start": 1_000_500, "core:comment": "here"},
                        {"core:sample_start": 999_900, "core:sample_count": 300, "core:comment": "straddles"},
                        {"core:sample_start": 10, "core:sample_count": 5, "core:comment": "before"}])
        assert m.captures == [(0, 1e6), (2000, 2e6)] and m.freq_at(2500) == 2e6
        assert [(a["core:sample_start"], a.get("core:sample_count"), a["core:comment"]) for a in m.annotations] == \
            [(500, None, "here"), (0, 200, "straddles")]
        assert m.raw["annotations"][0]["core:sample_start"] == 1_000_500   # as the file says

    def test_of_the_captures_before_the_file_the_last_holds_at_its_start(self, tmp_path):
        m = self.write(tmp_path, {"core:offset": 5000}, [{"core:sample_start": 0, "core:frequency": 1e6},
                                                         {"core:sample_start": 4000, "core:frequency": 2e6},
                                                         {"core:sample_start": 6000, "core:frequency": 3e6}])
        assert m.captures == [(0, 2e6), (1000, 3e6)] and m.freq == 2e6

    def test_a_later_captures_time_is_taken_back_to_the_first_sample(self, tmp_path):
        m = self.write(tmp_path, {}, [{"core:sample_start": 0},
                                      {"core:sample_start": 2000, "core:datetime": "2020-01-01T00:00:02Z"}])
        assert m.start_time == pytest.approx(sigmf_time("2020-01-01T00:00:00+00:00"), abs=1e-3)

    def test_the_first_captures_time_is_kept_as_written(self, tmp_path):
        m = self.write(tmp_path, {}, [{"core:sample_start": 0, "core:datetime": "2020-01-01T00:00:00.123456789Z"}])
        assert m.datetime == "2020-01-01T00:00:00.123456789Z"

    def test_a_later_time_without_a_rate_says_nothing(self, tmp_path):
        m = self.write(tmp_path, {"core:sample_rate": None},
                       [{"core:sample_start": 0}, {"core:sample_start": 2000, "core:datetime": "2020-01-01T00:00:02Z"}])
        assert m.datetime is None and m.start_time is None


def sigmf_time(text):
    return datetime.datetime.fromisoformat(text).timestamp()


class TestReplaceOnWindows:
    """Windows refuses to replace (or open) a file another process has open at that moment. Simulated: not run there"""
    def busy(self, monkeypatch, times):
        real, calls = os.replace, []
        def replace(src, dst):
            calls.append(dst)
            if len(calls) <= times:
                raise PermissionError(13, "Access is denied")
            real(src, dst)
        monkeypatch.setattr(os, "replace", replace)
        return calls

    def test_the_metadata_is_written_once_the_reader_lets_go(self, tmp_path, monkeypatch):
        monkeypatch.setattr(base_io, "_WINDOWS", True)
        calls = self.busy(monkeypatch, 3)
        sigmf.write(tmp_path / "w", "cf32", 1000)
        assert len(calls) == 4 and sigmf.read(tmp_path / "w").rate == 1000

    def test_one_that_never_lets_go_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(base_io, "_WINDOWS", True)
        monkeypatch.setattr(settings.io, "BUSY_SECONDS", 0.05)
        self.busy(monkeypatch, 10**9)
        with pytest.raises(PermissionError):
            sigmf.write(tmp_path / "w", "cf32", 1000)

    def test_elsewhere_a_permission_error_is_one(self, tmp_path, monkeypatch):
        monkeypatch.setattr(base_io, "_WINDOWS", False)
        calls = self.busy(monkeypatch, 1)
        with pytest.raises(PermissionError):
            sigmf.write(tmp_path / "w", "cf32", 1000)
        assert len(calls) == 1


class TestGain:
    def test_a_weak_signal_is_stored_larger_and_read_back_as_it_was(self, tmp_path):
        x = tone(1000, scale=0.01)
        with FileSink(tmp_path / "g.sigmf", "ci8", rate=1e6, scale=True, digital_gain=50) as out:
            out.write(x)
        g = meta_of(tmp_path / "g.sigmf")["global"]
        assert g["pysdrlib:gain"] == 50 and "pysdrlib:rx" not in g
        assert {"name": "pysdrlib", "version": sigmf.EXTENSION_VERSION, "optional": True} in g["core:extensions"]
        with File(tmp_path / "g.sigmf", scale=True) as f:
            back = f.read(1000)
        assert f.meta.gain == 50 and back.dtype == np.complex64
        np.testing.assert_allclose(back, x, atol=1 / 128 / 50)   # (without the gain: 1/128, as large as the signal)
        with File(tmp_path / "g.sigmf", scale=False) as f:                    # as stored: 50 times larger
            assert np.abs(f.read(1000)).max() == pytest.approx(0.5 * 128, abs=1)

    def test_samples_it_takes_past_full_scale_clip(self, tmp_path):
        with FileSink(tmp_path / "g.sigmf", "ci16", rate=1e6, scale=True, clip=True, digital_gain=4) as out:
            out.write(tone(100, scale=0.5))
        assert out.clipped

    @pytest.mark.parametrize("gain", [0, -1, float("inf"), float("nan")])
    def test_a_gain_that_is_no_factor(self, tmp_path, gain):
        with pytest.raises(ValueError, match="gain"):
            FileSink(tmp_path / "g.sigmf", "ci8", digital_gain=gain, scale=False)

    def test_a_raw_file_keeps_it_beside_it_or_cannot_keep_it(self, tmp_path):
        with FileSink(tmp_path / "g.cs8", "ci8", digital_gain=2, rate=1e6) as out:
            out.write(np.full(4, 0.25, np.complex64))
        assert File(tmp_path / "g.cs8").meta.gain == 2 and np.allclose(File(tmp_path / "g.cs8").read(4), 0.25)
        with pytest.raises(ValueError, match="metadata"):
            FileSink(tmp_path / "g.cs8", "ci8", digital_gain=2, sigmf=False)


class TestNoRate:
    def test_closing_without_a_rate_warns(self, tmp_path, caplog):
        with FileSink(tmp_path / "r.sigmf", "cf32", scale=False) as out:
            out.write(tone(10))
        assert "no sample rate" in caplog.text

    def test_a_rate_from_the_samples_does_not(self, tmp_path, caplog):
        with FileSink(tmp_path / "r.sigmf", "cf32", scale=False) as out:
            out.write(tone(10), meta=RxMeta(index=0, count=10, freq=1e8, rate=1e6))
        with FileSink(tmp_path / "raw.cfile", "cf32", scale=False, sigmf=False) as raw:
            raw.write(tone(10))
        assert "no sample rate" not in caplog.text


class TestOwnMetadata:
    def test_fields_and_annotations(self, tmp_path):
        with FileSink(tmp_path / "r.sigmf", "cf32", rate=1e6, extra={"myapp:site": "roof"}, scale=False) as out:
            out.write(tone(10))
            out.annotate("burst", count=5, label="x", **{"myapp:snr": 12})
            out.annotate("start", start=0)
        doc = meta_of(tmp_path / "r.sigmf")
        assert doc["global"]["myapp:site"] == "roof"
        assert doc["annotations"] == [
            {"core:sample_start": 0, "core:comment": "start"},
            {"core:sample_start": 10, "core:sample_count": 5, "core:label": "x", "core:comment": "burst", "myapp:snr": 12}]

    @pytest.mark.parametrize("key", ["site", "pysdrlib:gain", ":x", "x:"])
    def test_only_names_of_your_own(self, tmp_path, key):
        with pytest.raises(ValueError, match="namespace"):
            FileSink(tmp_path / "r.sigmf", "cf32", extra={key: 1}, scale=False)
        with FileSink(tmp_path / "r.sigmf", "cf32", rate=1e6, scale=False) as out, pytest.raises(ValueError, match="namespace"):
            out.annotate(**{key: 1})

    def test_core_fields_and_frequency_edges(self, tmp_path):
        with FileSink(tmp_path / "c.sigmf", "cf32", rate=1e6, extra={"core:author": "me"}, scale=False) as out:
            out.write(tone(10))
            out.annotate(start=0, count=5, freq=(99e6, 101e6))
            for bad in ((2, 1), (0, float("nan"))):
                with pytest.raises(ValueError, match="lower, upper"):
                    out.annotate(freq=bad)
        doc = meta_of(tmp_path / "c.sigmf")
        assert doc["global"]["core:author"] == "me"
        assert doc["annotations"] == [{"core:sample_start": 0, "core:sample_count": 5,
                                       "core:freq_lower_edge": 99e6, "core:freq_upper_edge": 101e6}]

    @pytest.mark.parametrize("key", ["core:datatype", "core:hw", "core:description", "core:offset", "core:", "core:frequency", "core:label"])
    def test_core_fields_the_sink_writes(self, tmp_path, key):
        with pytest.raises(ValueError):
            FileSink(tmp_path / "r.sigmf", "cf32", extra={key: 1}, scale=False)

    def test_opened_then_used_as_a_context(self, tmp_path, caplog):
        with FileSink(tmp_path / "w.cf32", open=True, scale=False) as out:
            out.write(tone(10))
        assert "already open" not in caplog.text and not out.is_open

    def test_description_is_text(self, tmp_path):
        with pytest.raises(TypeError, match="text"):
            FileSink(tmp_path / "d.sigmf", description=5, scale=False)

    def test_is_open(self, tmp_path):
        out = FileSink(tmp_path / "o.cf32", scale=False)
        assert not out.is_open
        with out:
            assert out.is_open
        assert not out.is_open

    def test_description(self, tmp_path):
        out = FileSink(tmp_path / "r.sigmf", "cf32", rate=1e6, description="roof antenna", scale=False)
        for _ in range(2):   # (it stands when the sink starts the file over)
            with out:
                out.write(tone(10))
            assert sigmf.read(tmp_path / "r.sigmf").description == "roof antenna"
        with FileSink(tmp_path / "n.sigmf", "cf32", rate=1e6, scale=False) as out:
            out.write(tone(10))
        assert sigmf.read(tmp_path / "n.sigmf").description is None

    def test_description_is_metadata(self, tmp_path):
        with pytest.raises(ValueError, match="SigMF"):
            FileSink(tmp_path / "r.cf32", description="x", scale=False, sigmf=False)


def test_digital_gain_keeps_the_middle_of_an_unsigned_format(tmp_path):
    with FileSink(tmp_path / "u.sigmf", "cu8", rate=1e6, digital_gain=2, scale=False) as out:
        out.write(np.array([128 + 127j, 130 + 128j], np.complex64))
    with File(tmp_path / "u.sigmf", scale=True) as f:
        stored = Formats.cu8.scale(np.array([128 + 127j, 130 + 128j], np.complex64))
        np.testing.assert_allclose(f.read(2), stored, atol=1 / 128)


def test_a_context_says_what_a_frequency_and_a_level_are_worth():
    from pysdrlib import RxContext
    from pysdrlib.base.caps import Chain
    bare = RxContext(freq=100e6, ppm_accuracy=0.5, level_offset=-10.0, level_accuracy=1.0)
    assert bare.freq_accuracy(100e6) == pytest.approx(50.0)
    assert bare.level_dbm(-30) == (-40.0, "antenna port", 1.0)
    lnb = Chain(lo=9.75e9, lo_accuracy=30e3, gain_db=50.0)
    sat = RxContext(freq=10.7e9, ppm_accuracy=0.5, chain=lnb, level_offset=-10.0)
    assert sat.freq_accuracy(10.7e9) == pytest.approx(math.hypot(0.95e9 * 0.5e-6, 30e3))
    assert sat.level_dbm(-30) == (-90.0, "antenna", None)
    unknown_gain = RxContext(freq=10.7e9, chain=Chain(lo=9.75e9), level_offset=-10.0)
    assert unknown_gain.level_dbm(-30) == (-40.0, "connector", None) and unknown_gain.freq_accuracy(10.7e9) is None
    assert RxContext().level_dbm(-30) is None


class TestMetadataByDefault:
    def test_where_each_name_puts_the_samples_and_the_metadata(self, tmp_path):
        from pysdrlib.file.sigmf import layout
        assert layout(tmp_path / "cap") == (tmp_path / "cap.sigmf-data", tmp_path / "cap.sigmf-meta", None)
        assert layout(tmp_path / "cap.sigmf")[:2] == (tmp_path / "cap.sigmf-data", tmp_path / "cap.sigmf-meta")
        assert layout(tmp_path / "cap.cu8") == (tmp_path / "cap.cu8", tmp_path / "cap.cu8.sigmf-meta", "cap.cu8")
        assert layout(tmp_path / "cap.cu8", sigmf=False) == (tmp_path / "cap.cu8", None, None)

    def test_a_raw_file_has_its_metadata_beside_it(self, tmp_path):
        with FileSink(tmp_path / "cap.cu8", rate=2e6, freq=433.92e6) as out:
            out.write(np.full(100, 0.5, np.complex64))
        assert out.sigmf and (tmp_path / "cap.cu8").stat().st_size == 200   # (the samples alone: what rtl_sdr writes)
        doc = meta_of(tmp_path / "cap.cu8")
        assert doc["global"]["core:dataset"] == "cap.cu8" and doc["global"]["core:datatype"] == "cu8"
        for name in ("cap.cu8", "cap.cu8.sigmf-meta", "cap.cu8.sigmf"):
            f = File(tmp_path / name)
            assert f.path == tmp_path / "cap.cu8" and f.rate == 2e6 and f.freq == 433.92e6 and f.fmt is Formats.cu8

    def test_two_raw_files_of_a_name_keep_their_own(self, tmp_path):
        for name, fmt, rate in (("cap.sigmf", "ci8", 1e6), ("cap.cu8", "cu8", 2e6), ("cap.cs16", "ci16", 3e6)):
            with FileSink(tmp_path / name, rate=rate, **({"fmt": fmt} if name.endswith("sigmf") else {})) as out:
                out.write(np.zeros(10, np.complex64))
        assert [File(tmp_path / n).rate for n in ("cap.sigmf", "cap.cu8", "cap.cs16")] == [1e6, 2e6, 3e6]

    def test_what_has_no_metadata(self, tmp_path):
        with FileSink(tmp_path / "x.cf32", sigmf=False) as raw:
            raw.write(np.zeros(4, np.complex64))
        assert raw.meta_path is None and File(tmp_path / "x.cf32").meta is None
        assert not FileSink(tmp_path / "x.ci4").sigmf      # (SigMF has no 4-bit datatype)
        assert not FileSink(tmp_path / "x.cf32", append=True).sigmf
        with pytest.raises(ValueError, match="sigmf=False"):
            FileSink(tmp_path / "x.ci4", sigmf=True)

class TestMalformedMetadata:
    """Metadata that is the wrong shape is a ValueError naming the file and the field, not a TypeError or an accepted value"""

    GLOBAL = {"core:datatype": "cf32_le", "core:sample_rate": 1e6}

    def meta(self, tmp_path, glob=None, **sections):
        base = tmp_path / "bad.sigmf-meta"
        base.write_text(json.dumps({"global": {**self.GLOBAL, **(glob or {})}, **sections}).replace("1e999", "Infinity"))
        (tmp_path / "bad.sigmf-data").write_bytes(b"")
        return tmp_path / "bad"

    @pytest.mark.parametrize("sections, field", [
        ({"captures": None}, "captures"),
        ({"captures": [5]}, "captures"),
        ({"captures": [{"core:sample_start": "x"}]}, "core:sample_start"),
        ({"captures": [{"core:sample_start": 2 ** 70}]}, "core:sample_start"),
        ({"captures": [{"core:sample_start": 0, "core:frequency": "x"}]}, "core:frequency"),
        ({"annotations": "../x"}, "annotations"),
        ({"annotations": [{"core:sample_start": None}]}, "core:sample_start"),
    ])
    def test_wrong_sections(self, tmp_path, sections, field):
        with pytest.raises(ValueError, match=field) as e:
            sigmf.read(self.meta(tmp_path, **sections))
        assert "bad.sigmf-meta" in str(e.value)

    @pytest.mark.parametrize("rate", ["x", True, "inf", "1e6"])
    def test_wrong_rates(self, tmp_path, rate):
        with pytest.raises(ValueError, match="core:sample_rate"):
            sigmf.read(self.meta(tmp_path, glob={"core:sample_rate": rate}))

    def test_a_non_finite_rate(self, tmp_path):
        path = self.meta(tmp_path)
        text = (tmp_path / "bad.sigmf-meta").read_text().replace("1000000.0", "-Infinity")
        (tmp_path / "bad.sigmf-meta").write_text(text)
        with pytest.raises(ValueError, match="core:sample_rate"):
            sigmf.read(path)

    def test_a_good_one_still_reads(self, tmp_path):
        m = sigmf.read(self.meta(tmp_path, captures=[{"core:sample_start": 0, "core:frequency": 100e6}], annotations=[]))
        assert m.rate == 1e6 and m.captures == [(0, 100e6)]
