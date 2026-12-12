"""`Oscillator`: a radio's reference, whose error moves its LO and its sample clock together, and whose phase wanders"""
import numpy as np

from .noise import Noise


class Oscillator:
    """ppm: the reference's error in parts per million: a radio's LO and sample clock are both that much high (a radio at
    +15 ppm transmits 1 GHz at 1 GHz + 15 kHz, and 1 MS/s at 1.000015 MS/s). phase_noise: (level, offset): the single-sideband
    noise, `level` dBc/Hz at `offset` Hz from the carrier, falling as 1/f^2 (a free-running oscillator: its phase is a Wiener
    process and its line a Lorentzian; S_phi ~ 2 L(f), so c = 4 pi^2 f^2 L(f) rad^2/s of phase variance). Approximate: nothing
    flattens the skirt near the carrier or at a far offset. seed: of the noise."""
    def __init__(self, ppm=0.0, phase_noise=None, seed=None):
        self.ppm = float(ppm)
        self.phase_noise = None
        self._c = 0.0
        if phase_noise is not None:
            level, offset = phase_noise
            if offset <= 0:
                raise ValueError(f"phase_noise is (dBc/Hz, offset Hz) with an offset above 0, not {phase_noise!r}")
            self.phase_noise = (float(level), float(offset))
            self._c = 4 * np.pi ** 2 * float(offset) ** 2 * 10 ** (float(level) / 10)
        self._noise = Noise(seed)
        self._theta = 0.0

    @property
    def scale(self) -> float:
        """What its LO frequency and sample rate are multiplied by"""
        return 1.0 + self.ppm * 1e-6

    def rotate(self, x, rate):
        """`x` (complex64) with its phase error, at `rate`: a new array. The phase runs on from the last call, so what is
        drawn never depends on how the samples are cut into blocks"""
        out = np.array(x, np.complex64, order="C")
        if self._c and len(out):
            self._theta = self._noise.rotate(out, self._theta, np.sqrt(self._c / rate))
        return out
