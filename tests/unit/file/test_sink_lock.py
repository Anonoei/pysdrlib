"""FileSink annotates where the reference clock was not locked (RxMeta.ref_locked)"""
import numpy as np

from dataclasses import replace

from pysdrlib.base.stream import RxMeta
from pysdrlib.file import FileSink


def _write(sink, n, index, locked):
    meta = RxMeta(index=index, count=n, freq=100e6, rate=1e6, ref_locked=locked)
    sink.write(np.zeros(n, np.complex64), meta)
    return index + n


def test_an_unlocked_stretch_is_annotated(tmp_path):
    with FileSink(tmp_path / "r.sigmf", "cf32") as sink:
        i = _write(sink, 100, 0, True)
        i = _write(sink, 100, i, False)
        i = _write(sink, 50, i, False)
        i = _write(sink, 100, i, True)
        i = _write(sink, 10, i, None)
        notes = [a for a in sink.annotations if a.get("core:label") == "unlocked"]
        assert [(a["core:sample_start"], a["core:sample_count"]) for a in notes] == [(100, 150)]


def test_one_still_unlocked_at_the_end_runs_to_the_last_sample(tmp_path):
    sink = FileSink(tmp_path / "r.sigmf", "cf32")
    sink.open()
    i = _write(sink, 100, 0, True)
    _write(sink, 40, i, False)
    sink.close()
    import json
    meta = json.loads((tmp_path / "r.sigmf-meta").read_text())
    notes = [a for a in meta["annotations"] if a.get("core:label") == "unlocked"]
    assert [(a["core:sample_start"], a["core:sample_count"]) for a in notes] == [(100, 40)]
