"""pysdrlib.clip_fraction and the base exception"""
import inspect

import numpy as np

import pysdrlib
from pysdrlib import err


def test_clip_fraction():
    x = np.array([0.98, -0.99j, 0.97 + 0.97j, 0], np.complex64)
    assert pysdrlib.clip_fraction(x) == 0.5 and pysdrlib.clip_fraction(x, level=0.97) == 0.75
    np.testing.assert_array_equal(pysdrlib.clip_fraction(np.stack([x, 0 * x])), [0.5, 0])
    assert pysdrlib.clip_fraction(x[:0]) == 0


def test_every_exception_has_the_public_base():
    classes = [c for _, c in inspect.getmembers(err, inspect.isclass) if issubclass(c, BaseException)]
    assert len(classes) > 10 and all(issubclass(c, err.Error) for c in classes if c.__module__ == err.__name__)
