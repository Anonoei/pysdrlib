"""What test_remote and the files split from it share"""
import sys

import pytest

zmq = pytest.importorskip("zmq")
import pysdrlib
from pysdrlib.remote import Server


@pytest.fixture(params=["tcp", "ipc"])
def server(request, tmp_path):
    if request.param == "ipc" and sys.platform == "win32":
        pytest.skip("ZeroMQ has no ipc:// transport on Windows")
    bind = "tcp://127.0.0.1:0" if request.param == "tcp" else f"ipc://{tmp_path}/c2"
    with Server(bind, devices=["sim"], lease=0, allow_tx=True) as s:
        yield s


@pytest.fixture
def dev(server, transport):
    d = pysdrlib.device("remote", server.endpoint, "sim", transport=transport)
    d.open()
    yield d
    if d.state["open"]:
        d.close()
