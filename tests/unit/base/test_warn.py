"""pysdrlib's warnings name the caller's line, not pysdrlib's (before 3.12 the frames to skip are counted by hand)"""
import inspect
import warnings

import pytest

from pysdrlib import warn


@pytest.mark.parametrize("issue", [warn.InvalidValue, warn.Dropped, warn.SlowLink, warn.RateMismatch], ids=lambda f: f.__name__)
def test_a_warning_is_attributed_to_the_line_that_called_in(issue):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        issue("x"); line = inspect.currentframe().f_lineno
    assert [(w.filename, w.lineno) for w in caught] == [(__file__, line)]
