"""Every PYSDRLIB_ variable the code reads is described in `pysdrlib._env.VARIABLES`, which the environment page is written from"""
import re
from pathlib import Path

from pysdrlib import _env

ROOT = Path(__file__).resolve().parents[3]
IGNORED = {"PYSDRLIB_SET_", "PYSDRLIB_"}   # (the mark's prefix, and a prefix a function takes)


def used():
    names = set()
    for base in ("src/pysdrlib", "tools", "tests/unit/conftest.py", "setup.py"):
        path = ROOT / base
        files = [path] if path.is_file() else [p for p in path.rglob("*") if p.suffix in (".py", ".pyi")]
        for p in files:
            if "vendor" in p.parts or "__pycache__" in p.parts:
                continue
            names |= set(re.findall(r"\bPYSDRLIB_[A-Z0-9_]*[A-Z0-9]\b", p.read_text(encoding="utf-8", errors="ignore")))
    return names - IGNORED


def test_every_variable_the_code_reads_is_described():
    missing = sorted(n for n in used() if n not in _env.VARIABLES and not n.startswith("PYSDRLIB_FFT_"))
    assert not missing, f"describe these in pysdrlib._env.VARIABLES: {missing}"


def test_every_variable_described_is_read_somewhere():
    names = used() | {n for n in _env.VARIABLES if not n.startswith("PYSDRLIB_")}
    assert not sorted(set(_env.VARIABLES) - names), "a variable in VARIABLES that nothing reads"
