import os
import socket
import sys
import tempfile
import time

# Each xdist worker is one process: its math libraries stay at one thread, so `-n auto` doesn't oversubscribe. Before
# anything imports numpy
for _var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

import pytest

from support.devices import HW, SPECS, fake_lib

# Each test process publishes and finds streams in a directory of its own, so parallel workers (`pytest -n`), and any
# streams really running on this machine, can't see each other's. Subprocesses inherit it
_streams = tempfile.TemporaryDirectory(prefix="pysdrlib-test-shm-", ignore_cleanup_errors=True)
os.environ["PYSDRLIB_SHM_DIR"] = _streams.name


@pytest.hookimpl(optionalhook=True)   # xdist's
def pytest_xdist_auto_num_workers(config):
    """`-n auto`: half the cores, so the machine stays usable while the suite runs; every core on CI (where `CI` is set,
    as GitHub does). PYSDRLIB_TEST_WORKERS chooses"""
    n = os.environ.get("PYSDRLIB_TEST_WORKERS")
    cores = os.cpu_count() or 2
    return int(n) if n else cores if os.environ.get("CI") else max(1, cores // 2)


@pytest.hookimpl(trylast=True)   # (after -m and -k have chosen)
def pytest_collection_modifyitems(config, items):
    """A test marked `transmit` puts a real radio on the air, which PYSDRLIB_HW=1 alone doesn't allow. And PYSDRLIB_TEST_SHARD=1/2:
    every second test from the first, so CI's jobs share a run without timings to keep"""
    if os.environ.get("PYSDRLIB_TX") != "1":
        skip = pytest.mark.skip(reason="transmits: set PYSDRLIB_TX=1")
        for item in items:
            if item.get_closest_marker("transmit"):
                item.add_marker(skip)
    if shard := os.environ.get("PYSDRLIB_TEST_SHARD"):
        k, n = map(int, shard.split("/"))
        config.hook.pytest_deselected(items=[x for i, x in enumerate(items) if i % n != k - 1])
        items[:] = items[k - 1::n]


@pytest.fixture(params=SPECS, ids=lambda spec: spec.name)
def spec(request):
    """Each hardware device in turn; contract tests take this and so run against all of them"""
    return request.param


@pytest.fixture(autouse=True)
def _no_usrp_held():
    """A device a test left open must not make the next test's unit busy"""
    yield
    held = sys.modules.get("pysdrlib.uhd.uhd")
    if held is not None:
        held._HELD.clear()


@pytest.fixture
def make_sdr(spec, monkeypatch):
    """Factory for the Python device over a fake driver: make_sdr(open_error=None) -> unopened device"""
    def make(open_error=None):
        monkeypatch.setattr(spec.device_module, "lib", fake_lib(spec, open_error))
        return spec.device_class()
    return make


@pytest.fixture
def sdr(make_sdr):
    """An opened device whose driver is a FakeDevice (`sdr.device`)"""
    dev = make_sdr()
    dev.open()
    return dev


@pytest.fixture(params=["zmq", "shm"])
def transport(request):
    """How a remote client gets its samples. Tests on one machine would only ever use shared memory (what "auto" picks
    there), so a client's fixture takes this and its tests run both ways"""
    return request.param


@pytest.fixture
def hardware(spec):
    """The extension's module for `spec`, if PYSDRLIB_HW=1 and one of its devices is attached"""
    if not HW:
        pytest.skip("set PYSDRLIB_HW=1 with the device attached")
    native = spec.native
    if not spec.present(native):
        pytest.skip(f"no {spec.name} device attached")
    return native


MDNS_LOCK_PORT = 47653


@pytest.fixture
def mdns_alone():
    """Of the tests that listen for or announce servers on the network, one runs at a time on a machine: several processes
    answering mDNS at once miss each other, as under `pytest -n`. The lock is a bound localhost port, which a process that
    dies lets go of"""
    deadline = time.monotonic() + 300
    with socket.socket() as lock:
        while True:
            try:
                lock.bind(("127.0.0.1", MDNS_LOCK_PORT))
                break
            except OSError:
                assert time.monotonic() < deadline, f"port {MDNS_LOCK_PORT} stayed taken"
                time.sleep(0.1)
        yield
