"""Tuning values live in their package's settings.py, read where they are used (docs/contributing.md, Settings)"""
import ast
import re
from pathlib import Path

import pytest

import pysdrlib

SRC = Path(pysdrlib.__file__).resolve().parent
SKIP = {"vendor", "_libs", "cache"}   # not ours, or built

FIXED = {   # What stays beside its code: hardware, standards, number formats, what both ends of a protocol hold
    "base/gain.py": "CLIP_LEVEL MAX_CLIP _HOPS",   # (the rule find_gain and clip_fraction define, public for programs to use)
    "__init__.py": "API_LEVEL",   # (what the release is, as its version is: not tuned)
    "radios.py": "_NETLINK_KOBJECT_UEVENT _WM_DEVICECHANGE _WM_DESTROY _DEVICE_EVENTS",   # (the system's numbers for its device messages)
    "base/stream.py": "_EPOCH_2000",
    "file/sink.py": "_EPOCH_PLAUSIBLE",
    "file/sigmf.py": "_LIMIT",   # (a sample number or a rate beyond this is no position in any file: not tuned)
    "hackrf/hackrf.py": "BASEBAND_FILTERS",
    "logger.py": "LOG_LEVEL_TRACE",
    "remote/protocol.py": "VERSION NO_INDEX FLAG_PACKED FLAG_BIG_ENDIAN FLAG_SHM FLAG_EVENT MAX_BLOCK_SAMPLES "
                          "RX_SEND_BLOCKS RX_RECV_BLOCKS TX_SEND_BLOCKS TX_RECV_BLOCKS",
    "scaffold.py": "CHECKOUT",   # (a path, though it reads as arithmetic)
    "shm/stream.py": "FORMAT",
}

FILES = {p.relative_to(SRC).as_posix(): ast.parse(p.read_text(encoding="utf-8"))
         for p in sorted(SRC.rglob("*.py")) if not SKIP & set(p.relative_to(SRC).parts)}
SETTINGS = [rel for rel in FILES if Path(rel).name == "settings.py"]


def _numeric(v):
    """A literal of numbers, or arithmetic over them and other constants"""
    for s in ast.walk(v):
        if isinstance(s, (ast.Call, ast.Dict, ast.Set, ast.DictComp, ast.ListComp, ast.Lambda)):
            return False
        if isinstance(s, ast.Constant) and (isinstance(s.value, bool) or not isinstance(s.value, (int, float))):   # (a flag is not a number)
            return False
        if isinstance(s, ast.Name) and not re.fullmatch(r"_?[A-Z0-9_]+", s.id):
            return False
    return True


def _constants(tree):
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [e.id for t in targets for e in (t.elts if isinstance(t, ast.Tuple) else [t]) if isinstance(e, ast.Name)]
            if names and all(re.fullmatch(r"_?[A-Z][A-Z0-9_]*", n) for n in names) and _numeric(node.value):
                yield from names


@pytest.mark.parametrize("rel", [rel for rel in FILES if rel not in SETTINGS])
def test_numbers_are_settings_or_fixed(rel):
    found = set(_constants(FILES[rel]))
    listed = set(FIXED.get(rel, "").split())
    assert not found - listed, \
        f"{rel}: {sorted(found - listed)} belong in the package's settings.py (or, never to be tuned, in FIXED here)"
    assert not listed - found, f"{rel}: {sorted(listed - found)} no longer there, take it out of FIXED"


def test_fixed_names_files_that_exist():
    assert not set(FIXED) - set(FILES)


@pytest.mark.parametrize("rel", FILES)
def test_settings_are_read_through_the_module(rel):
    """A name imported out of a settings.py would not follow a change made while running"""
    bad = [a.name for node in ast.walk(FILES[rel]) if isinstance(node, ast.ImportFrom)
           and (node.module or "").split(".")[-1] == "settings" for a in node.names]
    assert not bad, f"{rel} imports {bad} out of a settings module: import the module"


def _reads_settings(node):
    return any(isinstance(n, ast.Name) and n.id in ("settings", "root_settings") for n in ast.walk(node))


def _kept(body):
    """Values of the assignments and default arguments evaluated once, when a module or class is made"""
    for node in body:
        if isinstance(node, ast.ClassDef):
            yield from _kept(node.body)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            yield node.value
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield from (d for d in [*node.args.defaults, *node.args.kw_defaults] if d is not None)


@pytest.mark.parametrize("rel", FILES)
def test_settings_are_read_where_they_are_used(rel):
    """Not copied at module level, into a class attribute or into a default argument"""
    bad = [f"line {v.lineno}" for v in _kept(FILES[rel].body) if _reads_settings(v)]
    assert not bad, f"{rel}: {bad} take a setting once, at import: read it in the function"


@pytest.mark.parametrize("rel", SETTINGS)
def test_settings_import_nothing(rel):
    assert not [n for n in ast.walk(FILES[rel]) if isinstance(n, (ast.Import, ast.ImportFrom))]
