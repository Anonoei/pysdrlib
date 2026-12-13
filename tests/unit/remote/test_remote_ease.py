"""Running a server and reaching it made easy: short addresses, why a server didn't answer, --lan, fixed device ports,
a config file, a systemd unit or a Windows task, and a client that reconnects"""
import argparse
import socket
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

import numpy as np
import pytest

zmq = pytest.importorskip("zmq")

from pysdrlib import err, logger
from pysdrlib.remote import Client, RemoteDevice, Server
from pysdrlib.remote import cli, control, service
from pysdrlib.remote import settings as remote_settings


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --- addresses --- #

def test_a_client_takes_host_and_port():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        short = s.endpoint.removeprefix("tcp://")
        with Client(short) as c:
            assert c.address == s.endpoint and "sim" in c.types()
        d = RemoteDevice(short, "sim")
        d.open()
        try:
            assert d.address == s.endpoint
        finally:
            d.close()


def test_nothing_listening_is_told_apart():
    port = free_port()
    why = control.unreachable(f"tcp://127.0.0.1:{port}")
    assert "nothing listens" in why and "--lan" not in why   # (this machine: no point saying it)
    far = control.unreachable(f"tcp://192.0.2.1:{port}")   # (TEST-NET: nothing answers, or it is refused)
    assert "--lan" in far or "can't be reached" in far
    assert control.unreachable("ipc:///tmp/x") == ""


def test_no_answer_on_this_machine_is_nothing_listening(monkeypatch):
    """Windows tries a refused connection again for ~2 s, longer than the probe: on loopback that is still a refusal"""
    import socket
    def times_out(*args, **kwargs):
        raise TimeoutError("timed out")
    monkeypatch.setattr(socket, "create_connection", times_out)
    assert "nothing listens on 127.0.0.1:5" in control.unreachable("tcp://127.0.0.1:5")
    assert "can't be reached" in control.unreachable("tcp://192.0.2.1:5")


def test_a_silent_server_says_why():
    with pytest.raises(TimeoutError, match="nothing listens"):
        Client(f"127.0.0.1:{free_port()}", timeout=0.3)


def test_client_command_without_a_server_takes_this_machines(monkeypatch):
    monkeypatch.delenv("PYSDRLIB_SERVERS", raising=False)
    assert cli.prepare(["client", "list"]) == ["client", "tcp://localhost:5555", "list"]
    assert cli.prepare(["client", "--timeout", "2", "rx", "sim"])[3] == "tcp://localhost:5555"
    assert cli.prepare(["client", "host", "list"]) == ["client", "host", "list"]
    monkeypatch.setenv("PYSDRLIB_SERVERS", "radiohost")
    assert cli.prepare(["client", "list"])[1] == "tcp://radiohost:5555"
    monkeypatch.setenv("PYSDRLIB_SERVERS", "a,b")
    with pytest.raises(SystemExit, match="name one"):
        cli.prepare(["client", "list"])


def test_the_client_command_reaches_a_short_address(capsys):
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        cli.main(["client", s.endpoint.removeprefix("tcp://"), "list"])
    assert "no radios" in capsys.readouterr().out


# --- the server's options --- #

def server_args(*argv):
    return cli.build_parser().parse_args(["server", *argv])


def test_server_endpoints():
    assert cli.server_endpoints(server_args()) == ("tcp://127.0.0.1:5555", (5565, 5660))
    assert cli.server_endpoints(server_args("--lan")) == ("tcp://0.0.0.0:5555", (5565, 5660))
    assert cli.server_endpoints(server_args("--bind", "tcp://0.0.0.0:7000", "--max-devices", "2")) == ("tcp://0.0.0.0:7000", (7010, 7015))
    assert cli.server_endpoints(server_args("--port-range", "any"))[1] is None
    assert cli.server_endpoints(server_args("--port-range", "6000-6100"))[1] == (6000, 6100)
    assert cli.server_endpoints(server_args("--bind", "ipc:///tmp/x"))[1] is None
    with pytest.raises(SystemExit, match="--lan"):
        cli.server_endpoints(server_args("--lan", "--bind", "tcp://10.0.0.5:5555"))


def test_device_ports_are_the_lowest_free_in_the_range():
    low = free_port()
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, port_range=(low, low + 40)) as s:
        d = RemoteDevice(s.endpoint, "sim")
        d.open()
        try:
            ports = [int(ep.rpartition(":")[2]) for ep in d._endpoints.values()]
        finally:
            d.close()
    assert all(low <= p <= low + 40 for p in ports) and ports == sorted(ports)


def test_a_full_range_says_so():
    from pysdrlib.remote.worker import Sockets
    ctx = zmq.Context.instance()
    net = Sockets(ctx, "tcp", "127.0.0.1", (1, 0))   # (an empty range)
    sock = net.socket(zmq.PUB)
    try:
        with pytest.raises(zmq.ZMQError, match="no free port"):
            net.bind(sock, "x")
    finally:
        sock.close(0)


# --- config file, systemd --- #

def test_a_config_file_stands_for_options_and_the_command_line_wins(tmp_path):
    path = tmp_path / "server.toml"
    path.write_text('lan = true\ndevices = ["sim", "hackrf"]\nlease = 30\nshm = false\nopen = ["sim", "sim:channels=2"]\n')
    argv = service.expand(["server", "--config", str(path), "--lease", "5"])
    args = cli.build_parser().parse_args(argv)
    assert args.lan and args.devices == "sim,hackrf" and args.lease == 5.0 and args.shm is False
    assert args.open == ["sim", "sim:channels=2"]


@pytest.mark.parametrize("text, why", [("lease = [", "Invalid"), ("[table]\na = 1", "table"), ("config = 'x'", "doesn't go")])
def test_a_wrong_config_file_says_why(tmp_path, text, why):
    path = tmp_path / "bad.toml"
    path.write_text(text)
    with pytest.raises(SystemExit, match=why):
        service.config_args(path)


def test_the_unit_runs_this_python_with_the_options(tmp_path, monkeypatch):
    monkeypatch.setattr(service.sys, "executable", "/usr/bin/python3")   # (a unit is for Linux, wherever tested)
    options = service._server_options(["--lan", "--config", "rel.toml", "--install-service", "--user"])
    assert options == ["--lan", "--config", str((tmp_path.cwd() / "rel.toml").resolve())]
    text = service.unit(options, "radio", user_service=False)
    assert f"ExecStart={sys.executable} -m pysdrlib server --lan" in text and "User=radio" in text
    assert "WantedBy=multi-user.target" in text
    user = service.unit(options, "radio", user_service=True)
    assert "User=" not in user and "WantedBy=default.target" in user


def test_install_user_service(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert service.install(["--lan", "--install-service", "--user"]) == 0
    unit = tmp_path / "systemd" / "user" / "pysdrlib.service"
    assert "server --lan" in unit.read_text()
    assert "systemctl --user daemon-reload" in capsys.readouterr().out


def test_install_system_service_asks_sudo(monkeypatch, capsys):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(service.os, "geteuid", lambda: 1000, raising=False)   # (not on Windows)
    ran = []
    monkeypatch.setattr(service.subprocess, "run", lambda cmd, **k: ran.append(cmd) or SimpleNamespace(returncode=0))
    assert service.install(["--lan", "--install-service"]) == 0
    assert ran == [["sudo", sys.executable, "-m", "pysdrlib", "server", "--lan", "--install-service"]]


# --- reconnecting --- #

def test_a_client_reconnects_after_the_server_restarts(monkeypatch):
    monkeypatch.setattr(remote_settings.client, "RECONNECT_FIRST", 0.1)
    bind = f"tcp://127.0.0.1:{free_port()}"
    server = Server(bind, devices=["sim"], lease=0).start()
    d = RemoteDevice(bind, "sim", reconnect=True, transport="zmq", timeout=1.0)
    d.open()
    try:
        d.stall_timeout = 0.3
        d.initialize(freq=2e6, rate=1e6)
        d.set_rx_gain(0.25)
        d.start_rx()
        d.read(10_000, timeout=5)
        server.stop()
        server = Server(bind, devices=["sim"], lease=0).start()   # (a restart: the device is gone with it)
        deadline, events = time.monotonic() + 30, []
        while not any(e.kind == "reconnect" for e in events) and time.monotonic() < deadline:
            x, meta = d.read(10_000, timeout=20, meta=True)   # (what was queued from the old stream comes first)
            assert x.dtype == np.complex64 and len(x) == 10_000
            events += meta.events
        assert any(e.kind == "reconnect" and e.value > 0 for e in events)
        assert d.is_controller and d.state["rx"]
        assert d.get_rx_freq() == 2e6 and d.get_rx_sample_rate() == 1e6
        assert abs(d.get_rx_gain() - 0.25) < 0.05
    finally:
        d.close()
        server.stop()


def test_without_reconnect_a_lost_server_is_an_error(monkeypatch):
    bind = f"tcp://127.0.0.1:{free_port()}"
    server = Server(bind, devices=["sim"], lease=0).start()
    d = RemoteDevice(bind, "sim", transport="zmq", timeout=0.5)
    d.open()
    try:
        d.stall_timeout = 0.3
        d.initialize(rate=1e6)
        d.start_rx()
        d.read(1000, timeout=5)
        server.stop()
        with pytest.raises(err.Lost):
            d.read(10_000_000, timeout=10)
    finally:
        d._teardown()


# --- a format of each client's own --- #

def test_a_viewer_receives_in_its_own_format_beside_the_controller():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0, wire="cf32") as s:
        ctl = RemoteDevice(s.endpoint, "sim", transport="zmq")
        ctl.open()
        try:
            ctl.initialize(rate=1e6)
            ctl.start_rx()
            viewer = RemoteDevice(s.endpoint, id=ctl.id, transport="zmq", rx_wire="ci8")
            viewer.open()
            try:
                (a, ma), (b, mb) = ctl.read(200_000, timeout=10, meta=True), viewer.read(20_000, timeout=10, meta=True)
                assert a.dtype == b.dtype == np.complex64
                assert ctl.rx_wire == "cf32" and viewer.rx_wire == "ci8"
                # The sim's samples are 8-bit: in ci8 they are the same values, at the same stream index
                start = mb.index - ma.index
                assert 0 <= start <= len(a) - len(b) and not ma.gaps and all(at == 0 for at, _ in mb.gaps)   # (joined late)
                np.testing.assert_array_equal(a[start:start + len(b)], b)
                rx = s.workers[ctl.id].publisher.metrics()
                assert rx["profiles"] == {"ci8": 1} and rx["socket_subscribers"] == 2
            finally:
                viewer.close()
        finally:
            ctl.close()


def test_a_client_changes_its_format_while_receiving():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as s:
        d = RemoteDevice(s.endpoint, "sim", transport="zmq")
        d.open()
        try:
            d.initialize(rate=1e6)
            d.start_rx()
            d.read(10_000, timeout=10)
            assert d.set_rx_wire("ci16") == "ci16"
            got, deadline = 0, time.monotonic() + 10
            while time.monotonic() < deadline and not s.workers[d.id].publisher.metrics()["profiles"]:
                d.read(1000, timeout=5)
            for _ in range(5):
                x, m = d.read(20_000, timeout=10, meta=True)
                got += len(x)
                assert x.dtype == np.complex64 and not m.events or all(e.kind != "restart" for e in m.events)
            assert s.workers[d.id].publisher.metrics()["profiles"] == {"ci16": 1}
            d.set_rx_wire(None)
            d.read(20_000, timeout=10)
            assert got == 100_000 and d.rx_wire == d.wire
        finally:
            d.close()


def test_an_unknown_format_is_refused():
    with pytest.raises(ValueError, match="unknown wire format"):
        RemoteDevice("127.0.0.1:1", "sim", rx_wire="ci7")


def test_the_installed_service_has_a_memory_limit(tmp_path, monkeypatch):
    meminfo = tmp_path / "meminfo"   # a container's, which systemd's "50%" would not be half of
    meminfo.write_text("MemTotal:       12582912 kB\nMemFree:         1000 kB\n")
    monkeypatch.setattr(service, "MEMINFO", meminfo)
    assert "MemoryMax=6144M" in service.unit(["--lan"], "radio", user_service=False)
    assert "MemoryMax=4G" in service.unit(["--lan"], "radio", user_service=False, limit="4G")
    meminfo.unlink()
    assert "MemoryMax=50%" in service.unit(["--lan"], "radio", user_service=False)
    argv = ["--lan", "--memory-max", "4G", "--allow-tx", "--install-service"]
    assert service._server_options(argv) == ["--lan", "--allow-tx"] and service._memory_max(argv) == "4G"
    assert service._memory_max(["--memory-max=infinity"]) == "infinity"
    assert service._server_options(["--memory-max=1G", "--lan"]) == ["--lan"]


def _windows(monkeypatch, tmp_path, admin=True):
    """`service.install` as on Windows, wherever tested: -> the commands run, and the task XML made"""
    ran, made = [], []

    def run(cmd, **kwargs):
        ran.append(cmd)
        if cmd[0] == "schtasks":
            made.append(Path(cmd[cmd.index("/XML") + 1]).read_text(encoding="utf-16"))
        return SimpleNamespace(returncode=0, stdout="HOST\\radio\n")

    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(service.subprocess, "run", run)
    monkeypatch.setattr(service, "_is_admin", lambda: admin)
    monkeypatch.setattr(service, "log_file", lambda: tmp_path / "server.log")
    return ran, made


def _task_text(xml, path):
    ns = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"
    root = ElementTree.fromstring(xml.split("?>", 1)[1])
    found = root.find("/".join(ns + p for p in path.split("/")))
    return None if found is None else found.text or ""


def test_install_on_windows_makes_a_task_that_starts_at_boot_without_a_login(tmp_path, monkeypatch, capsys):
    ran, made = _windows(monkeypatch, tmp_path)
    assert service.install(["--lan", "--install-service"]) == 0
    xml, = made
    assert _task_text(xml, "Triggers/BootTrigger") is not None
    assert _task_text(xml, "Triggers/TimeTrigger/Repetition/Interval") == "PT1M"
    assert _task_text(xml, "Principals/Principal/LogonType") == "S4U"
    assert _task_text(xml, "Principals/Principal/UserId") == "HOST\\radio"
    assert _task_text(xml, "Settings/ExecutionTimeLimit") == "PT0S"
    arguments = _task_text(xml, "Actions/Exec/Arguments")
    assert arguments.startswith("-m pysdrlib server --lan --log-file ") and "--install-service" not in arguments
    said = capsys.readouterr().out
    assert "-LocalPort 5555,5565-5660" in said and "5353" in said and "server.log" in said


def test_a_windows_task_keeps_a_config_files_log_and_ports(tmp_path, monkeypatch, capsys):
    ran, made = _windows(monkeypatch, tmp_path)
    path = tmp_path / "server.toml"
    path.write_text('bind = "tcp://0.0.0.0:6000"\nlog-file = "mine.log"\n')
    assert service.install(["--config", str(path), "--install-service"]) == 0
    assert "--log-file" not in _task_text(made[0], "Actions/Exec/Arguments")
    said = capsys.readouterr().out
    assert "mine.log" in said and "-LocalPort 6000,6010-6105" in said and "5353" not in said


def test_a_windows_task_at_logon_needs_no_administrator(tmp_path, monkeypatch, capsys):
    ran, made = _windows(monkeypatch, tmp_path, admin=False)
    assert service.install(["--install-service"]) == 1 and not made
    assert service.install(["--install-service", "--user"]) == 0
    assert _task_text(made[0], "Triggers/LogonTrigger/UserId") == "HOST\\radio"
    assert _task_text(made[0], "Principals/Principal/LogonType") == "InteractiveToken"
    assert _task_text(made[0], "Actions/Exec/Command").endswith("pythonw.exe")
    assert "New-NetFirewallRule" not in capsys.readouterr().out   # (this machine only)
    assert service.install(["--memory-max", "1G", "--install-service", "--user"]) == 1


def test_the_server_logs_to_a_file(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "server.log"
    monkeypatch.setattr(cli, "_serve", lambda args, log: log.info("serving"))
    args = _server_args(["--log-file", str(path)])
    cli.run_server(args)
    assert "serving" in path.read_text() and path.read_text()[:2] == "20"   # (with the time)

    def fails(args, log):
        raise SystemExit("failed to open device: nothing there")

    monkeypatch.setattr(cli, "_serve", fails)
    with pytest.raises(SystemExit):
        cli.run_server(args)
    assert "ERROR: failed to open device: nothing there" in path.read_text()


def test_a_log_file_moves_aside_when_full(tmp_path, monkeypatch):
    path = tmp_path / "server.log"
    logger.configure(path=str(path), max_bytes=100)
    try:
        for i in range(10):
            logger.new("test").info("line %d %s", i, "x" * 40)
    finally:
        logger.unconfigure()
    assert "line 9" in path.read_text() and (tmp_path / "server.log.1").exists()


def _server_args(options):
    parser = argparse.ArgumentParser()
    cli.add_parsers(parser.add_subparsers())
    return parser.parse_args(["server", *options])


def test_a_server_that_is_gone_does_not_turn_lost_into_a_timeout_or_keep_a_device_from_closing():
    from pysdrlib import err
    bind = f"tcp://127.0.0.1:{free_port()}"
    server = Server(bind, devices=["sim"], lease=0).start()
    d = RemoteDevice(bind, "sim", transport="zmq", timeout=0.5)
    d.open()
    d.initialize(freq=2e6, rate=1e6)
    d.start_rx()
    real = d._c2.request

    def gone(op, **kw):   # (the server stopped answering)
        raise TimeoutError(f"no reply from {bind} to `{op}` within 0.5s")
    d._c2.request = gone
    stop = d.stop_rx
    d.stop_rx = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("no reply to `call` within 0.5s"))
    try:
        with pytest.raises(err.Lost):
            with d.stream(1000) as blocks:
                raise err.Lost("sim-0: the server doesn't answer")   # (what the loop got)
        d.stop_rx = stop
        d.close()   # (does not raise: the device is gone)
        assert not d.state["open"]
    finally:
        server.stop()
