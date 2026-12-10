"""What test_sim and the files split from it share"""
import numpy as np


def tone_hz(samples, fs):
    return np.fft.fftfreq(len(samples), 1 / fs)[np.argmax(np.abs(np.fft.fft(samples)))]
