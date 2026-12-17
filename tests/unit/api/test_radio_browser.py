"""RadioBrowser: the radios that can be opened, kept up to date"""
import socket
import threading
import time

import pysdrlib
from pysdrlib import RadioBrowser
from pysdrlib.remote import Server


class Told:
    def __init__(self):
        self.changes, self.seen = [], threading.Event()

    def __call__(self, radios, changes):
        self.changes.append([(what, r.target) for what, r in changes])
        self.seen.set()


def test_a_radio_that_is_opened_and_closed_on_a_server_is_told():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        told = Told()
        with RadioBrowser(on_change=told, servers=[host], local=False, interval=0.2, listen=False) as radios:
            assert not [r for r in radios.list() if r.state == "hosted"]
            sdr = pysdrlib.open(f"{host}/sim")
            try:
                radios.refresh()
                assert [r for r in radios.list() if r.state == "hosted"]
                assert any(what in ("attached", "changed") for batch in told.changes for what, _ in batch)
            finally:
                sdr.close()
            radios.refresh()
            assert not [r for r in radios.list() if r.state == "hosted"]


def test_a_server_that_does_not_answer_keeps_its_radios_for_a_few_looks_then_loses_them(monkeypatch):
    from pysdrlib import settings
    monkeypatch.setattr(settings.radios, 'TIMEOUT', 0.5)
    server = Server("tcp://127.0.0.1:0", devices=["sim"], lease=0).start()
    host = server.endpoint.removeprefix("tcp://")
    sdr = pysdrlib.open(f"{host}/sim")
    told = Told()
    with RadioBrowser(on_change=told, servers=[host], local=False, interval=60, listen=False) as radios:
        before = len(radios.list())
        assert before
        server.stop()
        radios.refresh()
        assert len(radios.list()) == before                 # one look without an answer: they stay
        radios.refresh()
        assert not radios.list()                            # two: they are gone
        assert any(what == "detached" for batch in told.changes for what, _ in batch)
    try:
        sdr.close()
    except Exception:
        pass


def test_the_systems_usb_message_makes_a_look_at_once():
    told = Told()
    a, b = socket.socketpair()
    with RadioBrowser(on_change=told, local=True, virtual=True, interval=60, listen=False) as radios:
        radios._uevents = a
        radios._wake()                       # (the thread now waits on the socket too)
        time.sleep(0.2)
        looks = []
        real = radios._look
        radios._look = lambda: (looks.append(1), real())
        b.send(b"add@/devices/pci/usb1\0SUBSYSTEM=usb\0")
        deadline = time.monotonic() + 3
        while not looks and time.monotonic() < deadline:
            time.sleep(0.05)
        assert looks
        looks.clear()
        b.send(b"add@/devices/virtual/net\0SUBSYSTEM=net\0")   # (not USB: no look)
        time.sleep(0.8)
        assert not looks
    a.close()
    b.close()


def test_the_browser_is_in_the_api():
    assert pysdrlib.has("RadioBrowser") and pysdrlib.has("RadioBrowser.refresh") and pysdrlib.has("RadioBrowser.revision") and not pysdrlib.has("RadioBrowser.nope")


def test_usb_events_wait_is_a_plain_wait_without_messages():
    import threading
    import time

    from pysdrlib.radios import UsbEvents
    usb = UsbEvents()
    stop = threading.Event()
    t = time.monotonic()
    assert usb.wait(0.2, stop) in (False, True)
    stop.set()
    assert usb.wait(5, stop) is False       # a set stop ends the wait at once
    assert time.monotonic() - t < 2
    usb.close()
    assert usb.wait(0.05) is False


def test_a_browser_can_start_on_its_own_thread_pause_and_change_servers():
    import time

    import pysdrlib
    from pysdrlib import RadioBrowser
    seen, errors = [], []
    b = RadioBrowser(on_change=lambda r, c: seen.append(c), on_error=errors.append, servers=[], local=False, virtual=True,
                     interval=0.2, block=False)
    try:
        assert b.wait(10)
        assert b.servers() == []
        rev = b.revision
        b.pause()
        time.sleep(0.5)
        r0 = b.revision
        b.add_server("127.0.0.1:1")          # nothing there: it is told once as failing
        assert b.servers() == [pysdrlib.targets.endpoint("127.0.0.1:1")]
        deadline = time.monotonic() + 10
        while not errors and time.monotonic() < deadline:
            time.sleep(0.05)
        assert errors and errors[0][0][0] == pysdrlib.targets.endpoint("127.0.0.1:1")
        assert b.revision > r0 >= rev
        n = len(errors)
        b.remove_server("127.0.0.1:1")
        deadline = time.monotonic() + 10
        while len(errors) == n and time.monotonic() < deadline:
            time.sleep(0.05)
        assert errors[-1] == []                # no server fails now
        assert b.servers() == []
        b.resume()
    finally:
        b.close()
