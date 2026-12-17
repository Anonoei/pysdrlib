"""What test_air and the files split from it share"""
import numpy as np
import pytest

from pysdrlib.air import Air
from pysdrlib.sim import Sim


@pytest.fixture
def air(tmp_path):
    return Air("test", directory=str(tmp_path))


def pair(air, rx_cf=100e6, rx_fs=2e6, block=8192, **rx_kw):
    tx = Sim(realtime=False, transmit=True, air=air)
    rx = Sim(realtime=False, air=air, block_samples=block, **rx_kw)
    tx.open()
    rx.open()
    rx.initialize(freq=rx_cf, rate=rx_fs)
    return tx, rx


def heard(rx, blocks):
    rx.pump(blocks)
    return rx.get_samples()


def tone(n, fs, f, level=0.5):
    return (level * np.exp(2j * np.pi * f * np.arange(n) / fs)).astype(np.complex64)


def peak(x, fs):
    return np.fft.fftfreq(len(x), 1 / fs)[np.argmax(np.abs(np.fft.fft(x)))]
