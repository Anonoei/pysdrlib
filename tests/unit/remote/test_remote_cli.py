"""The remote command line, and the wire formats"""
import time

import numpy as np
import pytest

zmq = pytest.importorskip("zmq")
import pysdrlib
from pysdrlib import err
from pysdrlib.remote import Client, RemoteDevice, Server
from pysdrlib.remote.cli import main as cli
from support.remote_rigs import dev, server  # noqa: F401 (fixtures are used by name)


class TestCli:
    def test_list_info_set_rx_watch(self, server, tmp_path, capsys):
        cli(["client", server.endpoint, "list"])
        assert "sim" in capsys.readouterr().out

        worker, _ = server.open_device("sim")
        cli(["client", server.endpoint, "info", worker.id])
        assert '"name": "Simulated"' in capsys.readouterr().out

        cli(["client", server.endpoint, "set", worker.id, "rx_freq=200e6", "rx_if_gain=7"])
        out = capsys.readouterr().out
        assert "200000000.0" in out and "set_rx_if_gain(7) -> 7" in out
        assert worker.device.get_rx_freq() == 200e6
        assert worker.token is None     # `set` released control again

        out_file = tmp_path / "w.cfile"
        cli(["client", server.endpoint, "rx", "sim", "--rate", "1e6", "--set", "rx_if_gain=5", "-n", "50000", "-o", str(out_file)])
        assert np.fromfile(out_file, dtype=np.complex64).size == 50000

        worker.device.set_rx_sample_rate(1e6)
        worker.claim()
        worker.device.start_rx()
        worker.streaming.set()
        cli(["client", server.endpoint, "watch", worker.id, "-n", "30000", "-o", str(out_file)])
        assert np.fromfile(out_file, dtype=np.complex64).size == 30000

    def test_rx_records_sigmf_in_any_format(self, server, tmp_path, capsys):
        out = tmp_path / "cap.sigmf"
        cli(["client", server.endpoint, "rx", "sim", "--freq", "433e6", "--rate", "1e6", "-n", "100000", "-f", "ci8",
             "-o", str(out)])
        assert "wrote 100,000 samples" in capsys.readouterr().out
        f = pysdrlib.File(out, scale=True)
        assert f.fmt is pysdrlib.Formats.ci8 and f.max_samp == 100_000
        assert f.rate == 1e6 and f.freq == 433e6 and f.meta.raw["global"]["core:hw"].startswith("sim")
        with f:
            x = f.read(4096)
        assert 0.4 < np.abs(x).mean() < 0.6   # sim's tone, at half scale, survived the trip through int8

        raw = tmp_path / "cap.cu8"
        cli(["client", server.endpoint, "rx", "sim", "--rate", "1e6", "-t", "0.2", "-f", "cu8", "--sigmf", "-o", str(raw)])
        kept = pysdrlib.File(raw)   # (the samples where named, the metadata beside them)
        assert kept.fmt is pysdrlib.Formats.cu8 and kept.rate == 1e6 and kept.meta_path == tmp_path / "cap.cu8.sigmf-meta"
        assert pysdrlib.File(out).fmt is pysdrlib.Formats.ci8   # (cap.sigmf's own metadata is untouched)
        with pytest.raises(SystemExit, match="unknown format"):
            cli(["client", server.endpoint, "rx", "sim", "-n", "10", "-f", "cx99", "-o", str(raw)])

    def test_rx_with_auto_gain(self, server, tmp_path, capsys):
        out = tmp_path / "auto.sigmf"
        cli(["client", server.endpoint, "--timeout", "2", "rx", "sim", "--rate", "1e6", "--gain", "auto",
             "--headroom", "6", "-n", "20000", "-o", str(out)])
        assert "auto gain:" in capsys.readouterr().out
        f = pysdrlib.File(out)
        assert f.max_samp == 20_000 and f.meta.context.gains

    def test_open_arguments(self, tmp_path, capsys):
        """--arg (client) and --open TYPE:KEY=VALUE (server) reach the device's open(): here a recording"""
        from pysdrlib.remote import cli as rcli
        assert rcli._open_spec("file:path=/x/cap.sigmf, loop=true,rate=2e6") == \
            ("file", {"path": "/x/cap.sigmf", "loop": True, "rate": 2e6})
        assert rcli._open_spec("sim") == ("sim", {})
        rec = tmp_path / "rec.sigmf"
        with pysdrlib.FileSink(rec, "cf32", rate=1e6, freq=144e6) as out:
            out.write(np.full(10_000, 0.5, np.complex64))
        with Server("tcp://127.0.0.1:0", devices=["file"], lease=0, client_args={"file": ["path", "loop"]}) as s:
            out = tmp_path / "copy.sigmf"
            cli(["client", s.endpoint, "rx", "file", "--arg", f"path={rec}", "--arg", "loop=true", "-n", "25000",
                 "-o", str(out)])
            assert "freq=144,000,000" in capsys.readouterr().out
            f = pysdrlib.File(out)
            assert f.max_samp == 25_000 and f.freq == 144e6 and f.rate == 1e6
            dtype, kwargs = rcli._open_spec(f"file:path={rec},loop=false")
            worker, _ = s.open_device(dtype, kwargs=kwargs)
            assert worker.device.loop is False and worker.device.length == 10_000

    def test_stats(self, server, capsys):
        dev = pysdrlib.device("remote", server.endpoint, "sim", transport="zmq", program="stats test")
        dev.open()
        try:
            dev.initialize(freq=100e6, rate=1e6)
            dev.start_rx()
            dev.read(50_000, timeout=5)
            with Client(server.endpoint) as c:
                m = c.metrics()["devices"][dev.id]
                assert c.metrics(dev.id)["devices"].keys() == {dev.id}
            assert m["streaming"] and m["controlled"] and m["program"] == "stats test"
            assert m["rx"]["samples"] >= 50_000 and m["rx"]["bytes"] > 50_000 * 2 and m["rx"]["socket_subscribers"] == 1
            assert m["device"]["samples"] >= m["rx"]["samples"] and m["device"]["dropped"] == 0
            assert m["control"]["calls"] >= 3 and m["control"]["errors"] == 0
            cli(["client", server.endpoint, "stats"])
            out = capsys.readouterr().out
            assert f"{dev.id} (sim, controlled by stats test at " in out and "subscribers: 1 socket" in out
            cli(["client", server.endpoint, "stats", dev.id, "--json"])
            assert '"rx_samples"' not in capsys.readouterr().out   # the shaped metrics, not the raw counters
            dev.stop_rx()
        finally:
            dev.close()
        with pytest.raises(SystemExit, match="no hosted device"):
            cli(["client", server.endpoint, "stats", "sim-99"])

    def test_the_server_logs_stats(self, caplog):
        import logging
        with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, stats_interval=0.2) as s:
            dev = pysdrlib.device("remote", s.endpoint, "sim")
            dev.open()
            dev.initialize(freq=100e6, rate=1e6)
            dev.start_rx()
            with caplog.at_level(logging.INFO, logger="pysdrlib.remote.server"):
                t = time.monotonic()
                while time.monotonic() - t < 0.6:
                    dev.read(10_000, timeout=5)
            dev.close()
        assert any("MS/s published" in r.getMessage() and "shm subscriber" in r.getMessage() for r in caplog.records)

    def test_errors_are_one_line(self, server):
        with pytest.raises(SystemExit, match="no hosted device"):
            cli(["client", server.endpoint, "info", "sim-42"])
        with pytest.raises(SystemExit, match="no such file"):
            cli(["client", server.endpoint, "tx", "sim", "-i", "/nonexistent.cfile", "--init", "transmit=True"])

    def test_unreachable(self):
        with pytest.raises(SystemExit, match="no reply"):
            cli(["client", "tcp://127.0.0.1:1", "--timeout", "0.3", "list"])


class TestWire:
    def test_native_is_the_default_and_smaller(self, dev):
        assert dev.capabilities["native_wire"] == "ci8" and dev.wire == "ci8"
        dev.initialize(rate=1e6)
        dev.start_rx()
        dev.read(10_000, timeout=10)
        assert dev.wire == "ci8"

    def test_native_is_lossless(self, server):
        # The sim's tone is exactly representable in int8, so what arrives equals the driver's own output
        with pysdrlib.device("remote", server.endpoint, "sim", init_kwargs={"block_samples": 4096}) as d:
            d.initialize(rate=1e6)
            sim = server.workers[d.id].device
            expected = sim.SAMPLE_FORMAT.to_complex64(sim._raw)
            d.start_rx()
            assert np.array_equal(d.read(4096, timeout=10), expected)

    @pytest.mark.parametrize("name", ["native", "cf32", "ci8", "ci16", "ci12p", "cu8"])
    def test_select_each_format(self, server, name):
        with pysdrlib.device("remote", server.endpoint, "sim", wire=name) as d:
            d.initialize(rate=1e6)
            d.start_rx()
            x = d.read(50_000, timeout=10)
            assert x.dtype == np.complex64 and np.max(np.abs(x)) <= 1.0
            assert abs(np.abs(x).mean() - 0.5) < 0.02       # the sim's 0.5 amplitude tone, whatever the format

    def test_switch_while_streaming(self, dev):
        dev.initialize(rate=1e6)
        dev.start_rx()
        dev.read(10_000, timeout=10)
        assert dev.set_wire("cf32") == "cf32" and dev.wire == "cf32"
        assert dev.read(300_000, timeout=10).size == 300_000
        assert dev.set_wire("native") == "ci8"
        assert dev.read(300_000, timeout=10).size == 300_000
        assert dev.dropped_blocks == 0

    def test_viewer_sees_and_cannot_change(self, server, dev):
        dev.set_wire("ci16")
        with RemoteDevice(server.endpoint, id=dev.id) as v:
            assert v.wire == "ci16"
            with pytest.raises(err.NotController):
                v.set_wire("ci8")

    def test_bad_format_rejected(self, dev):
        with pytest.raises(ValueError, match="unknown wire format"):
            dev.set_wire("int3")
        assert dev.wire == "ci8"

    def test_server_default(self):
        with Server("tcp://127.0.0.1:0", devices=["sim"], wire="cf32") as s:
            with RemoteDevice(s.endpoint, "sim") as d:
                assert d.wire == "cf32"
        with pytest.raises(ValueError):
            Server("tcp://127.0.0.1:0", wire="int3")

    @pytest.mark.parametrize("flag", ["--rx-wire", "--wire"])
    def test_cli_wire(self, server, tmp_path, capsys, flag):
        cli(["client", server.endpoint, "rx", "sim", flag, "ci16", "--rate", "1e6", "-n", "20000", "-o", str(tmp_path / "w")])
        assert "wire=ci16" in capsys.readouterr().out

    @pytest.mark.parametrize("wire, atol", [("native", 1 / 127), ("ci16", 2 / 32768), ("cf32", 1e-7)])
    def test_cli_tx(self, server, tmp_path, capsys, monkeypatch, wire, atol):
        from pysdrlib.sim.sim import Sim
        made, init = [], Sim.__init__
        monkeypatch.setattr(Sim, "__init__", lambda self, *a, **k: (init(self, *a, **k), made.append(self))[0])   # the CLI closes its device
        a = np.exp(2j * np.pi * 0.01 * np.arange(150_000)).astype(np.complex64)   # more than one chunk
        a.tofile(tmp_path / "in.cfile")
        cli(["client", server.endpoint, "tx", "sim", "-i", str(tmp_path / "in.cfile"), "--init", "transmit=True",
             "--rate", "1e6", "--tx-wire", wire])
        out = capsys.readouterr().out
        assert "transmitted 150,000 samples" in out and "tx_wire=" + ("ci8" if wire == "native" else wire) in out
        (sim,) = made
        assert np.allclose(np.concatenate(sim.transmitted[0]), a, atol=atol)
