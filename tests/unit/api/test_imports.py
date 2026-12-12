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


@pytest.mark.parametrize("argv", [["udev"], ["build"], ["images", "--list"], ["update", "--help"]], ids=" ".join)
def test_the_setup_commands_need_neither_numpy_nor_the_device_stack(argv):
    run("import sys\nfrom pysdrlib._ext import build\nbuild.source_checkout = lambda: None\n"   # (compiles nothing here)
        "from pysdrlib.cli import main\n"
        f"try:\n    main({argv!r})\nexcept SystemExit as e:\n    assert not e.code, e.code\n"
        "heavy = {'numpy', 'pysdrlib.devices', 'pysdrlib.base.device', 'pysdrlib.file'} & set(sys.modules)\n"
        "assert not heavy, heavy")


def test_require():
    pysdrlib.require("0.1")
    pysdrlib.require(pysdrlib.__version__)
    with pytest.raises(ImportError, match="99.0"):
        pysdrlib.require("99.0")
    with pytest.raises(ValueError):
        pysdrlib.require(">=1")
