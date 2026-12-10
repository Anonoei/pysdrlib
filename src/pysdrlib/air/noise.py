"""`Noise`: a stream of standard normal numbers that is a function of its seed and position alone (the loops of
csrc/pysdrlib_native/include/air/mix_loops.inl): the same noise whatever the block sizes, thread or CPU's vector width"""
import numpy as np

from ..base.lib import samples as _samples


class Noise:
    """seed: an int or a list of ints (None: new each time); `path` tells apart the streams of one seed (a receiver's
    link and its ADC, say)"""
    def __init__(self, seed=None, *path):
        entropy = None if seed is None else [*np.atleast_1d(seed).tolist(), *path]
        self.key = [int(w) for w in np.random.SeedSequence(entropy).generate_state(4, np.uint32)]
        self.counter = 0

    def add(self, out, sigma):
        """out (a complex64 array, in place) += `sigma` times a standard normal in each of I and Q; on from where it was"""
        _samples.noise_add(out, self.key, self.counter, float(sigma))
        self.counter += len(out)
        return out

    def rotate(self, out, theta, step):
        """out *= exp(i phase) in place, the phase starting at `theta` and walking by `step` radians (one standard
        deviation) a sample; returns the phase it ends at"""
        end = _samples.phase_walk(out, float(theta), float(step), self.key, self.counter)
        self.counter += len(out)
        return end
