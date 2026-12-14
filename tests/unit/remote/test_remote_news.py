"""Controls set while nothing receives reach a client's on_event, with no polling of the revision"""
import threading
import time

import pytest

pytest.importorskip("zmq")

import pysdrlib
from pysdrlib import controls
from pysdrlib.remote import Server


def _wait(cond, seconds=3.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_a_viewer_hears_a_control_the_controller_sets_while_nothing_receives():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        boss = pysdrlib.open(f"{host}/sim")
        view = pysdrlib.open(f"{host}/{boss.id}")
        try:
            heard, who = [], []
            view.on_event(lambda e: (heard.append((e.kind, e.value)), who.append(threading.current_thread().name)), kinds={"ppm", "gain_mode"})
            time.sleep(0.3)   # (the subscription reaches the server)
            controls.apply(boss, "ppm", "2.5")
            assert _wait(lambda: ("ppm", 2.5) in heard), heard
            assert all(name.endswith("-news") for name in who)
        finally:
            view.close()
            boss.close()


def test_no_listener_for_a_setting_starts_no_thread():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        boss = pysdrlib.open(f"{host}/sim")
        try:
            boss.on_event(lambda e: None, kinds={"loss"})
            assert boss._news is None
            boss.on_event(lambda e: None, kinds={"freq"})
            assert boss._news is not None
        finally:
            boss.close()
        assert boss._news is None


def test_a_viewer_that_is_not_reading_hears_a_control_while_the_controller_streams():
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        host = server.endpoint.removeprefix("tcp://")
        boss = pysdrlib.open(f"{host}/sim")
        view = pysdrlib.open(f"{host}/{boss.id}")
        stop = threading.Event()
        def read():
            while not stop.is_set():
                try:
                    boss.read(4096, timeout=1)
                except Exception:
                    pass
        try:
            heard = []
            view.on_event(lambda e: heard.append((e.kind, e.value)), kinds={"ppm"})
            time.sleep(0.3)
            boss.set_rx_sample_rate(1e6)
            boss.start_rx()
            reader = threading.Thread(target=read)
            reader.start()
            time.sleep(0.3)
            controls.apply(boss, "ppm", "2.5")
            assert _wait(lambda: ("ppm", 2.5) in heard), heard
        finally:
            stop.set()
            reader.join()
            boss.stop_rx()
            view.close()
            boss.close()
