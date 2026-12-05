"""`import pysdrlib` imports each part when it is first used"""
import subprocess
import sys

import pytest

import pysdrlib


def run(code):
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.parametrize("statement", ["import pysdrlib", "from pysdrlib import units, status, err, warn",
                                       "from pysdrlib.status import Status"])
def test_the_light_parts_need_no_numpy(statement):
    run(f"{statement}\nimport sys\nassert 'numpy' not in sys.modules and 'pysdrlib.base' not in sys.modules")


def test_every_export_and_submodule_is_there_when_asked_for():
    run("import pysdrlib\nfor name in pysdrlib.__all__: getattr(pysdrlib, name)\n"
        "pysdrlib.sim, pysdrlib.base, pysdrlib.file, pysdrlib.targets\nassert callable(pysdrlib.record)")
    assert set(pysdrlib.__all__) <= set(dir(pysdrlib))
    with pytest.raises(AttributeError, match="nothing_here"):
        pysdrlib.nothing_here


def test_a_star_import_gets_them():
    run("from pysdrlib import *\nassert Device and record and units")
