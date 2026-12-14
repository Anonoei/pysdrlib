"""The shape of the API, kept so that a change to it is a decision: the level a program can ask for (`pysdrlib.has`,
`API_LEVEL`), a getter for every setter, a control that says where it goes, and no new if/elif chains on strings.
(AGENTS.md, "Adding to the API", says why and what to do when one of these fails.)"""
import ast
import importlib.util
import json
import pathlib

import pytest

import pysdrlib
from pysdrlib import controls

ROOT = pathlib.Path(__file__).resolve().parents[3]


def _tool():
    spec = importlib.util.spec_from_file_location("api_level", ROOT / "tools" / "api_level.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------- the level
def test_the_api_level_is_raised_when_the_calls_change():
    tool = _tool()
    record = json.loads(tool.RECORD.read_text())
    calls = tool.shape()
    if tool.digest(calls) == record["digest"] and pysdrlib.API_LEVEL == record["level"]:
        return
    was, now = record["calls"], calls
    added = sorted(k for k in now if k not in was)
    removed = sorted(k for k in was if k not in now)
    changed = sorted(k for k in now if k in was and now[k] != was[k])
    what = f"added {added}, removed {removed}, changed {changed}"
    if pysdrlib.API_LEVEL == record["level"]:
        pytest.fail(f"Device's calls changed ({what}) and pysdrlib.API_LEVEL is still {record['level']}: raise it (and add the "
                    "changelog's line), then run `python tools/api_level.py`")
    pytest.fail(f"pysdrlib.API_LEVEL is {pysdrlib.API_LEVEL} and the record says {record['level']} (calls: {what}): "
                "run `python tools/api_level.py`")


def test_a_removed_call_is_a_breaking_change_said_in_the_changelog():
    tool = _tool()
    record = json.loads(tool.RECORD.read_text())
    gone = sorted(k for k in record["calls"] if k not in tool.shape())
    if gone:
        pytest.fail(f"{gone} were removed from Device: a call goes through a deprecation first (a warning for a release), "
                    "and the changelog's Upgrading says it")


def test_has_says_a_call_and_a_keyword_of_it():
    assert pysdrlib.has("tune_rx") and pysdrlib.has("read") and pysdrlib.has("read.at_gain")
    assert not pysdrlib.has("no_such_call") and not pysdrlib.has("read.no_such_keyword") and not pysdrlib.has("_read")
    assert pysdrlib.has("label") and not pysdrlib.has("label.x")   # (a property has no keywords)
    assert not pysdrlib.has("") and not pysdrlib.has(".at_gain")
    assert pysdrlib.has("RxMeta.clip") and pysdrlib.has("Setting.when") and not pysdrlib.has("RxMeta.nope")
    assert pysdrlib.has("fft.rfft.simd") and pysdrlib.has("fft") and not pysdrlib.has("fft.rfft.nope") and not pysdrlib.has("fft.nope")
    pysdrlib.require_api(1)
    with pytest.raises(ImportError):
        pysdrlib.require_api(pysdrlib.API_LEVEL + 1)


# ---------------------------------------------------------------- state that can be read back
# A setter with no getter is a program reading the state back from what it set. Each of these says where it is read.
SETTERS_READ_ELSEWHERE = {
    "set_bias_t": "get_setting('bias_t'): a device-specific setting",
    "set_description": "a label for the radio: `label`, `caps.info`",
    "set_level_table": "get_level_calibration",
    "set_rx_chain": "get_rx_context().chain",
    "set_tx_chain": "the chain is the operator's: `caps.chains`",
    "set_rx_channels": "rx_channels",
    "set_rx_overload_level": "a threshold for the converter's overload count: written only",
    "set_station": "the station is `caps.info`",
}


def test_every_setter_has_a_getter():
    from pysdrlib.base.device import Device
    names = {n for n in dir(Device) if not n.startswith("_")}
    missing = []
    for name in sorted(n for n in names if n.startswith("set_")):
        stem = name[4:]
        if not any(c in names for c in (f"get_{stem}", f"is_{stem}", stem, f"get_{stem}s")) and name not in SETTERS_READ_ELSEWHERE:
            missing.append(name)
    assert not missing, (f"{missing} can be set and not read back: add `get_*` (or `is_*`), which a program shows and a remote "
                         "client asks, or say where it is read in SETTERS_READ_ELSEWHERE")


def test_the_getters_of_the_exceptions_exist():
    from pysdrlib.base.device import Device
    assert all(n in dir(Device) for n in SETTERS_READ_ELSEWHERE)   # (a removed setter leaves its line behind)


# ---------------------------------------------------------------- controls say where they go
def test_every_drivers_settings_name_a_group_and_what_they_depend_on():
    from pysdrlib import _registry
    keys = {"gain_mode", "headroom_db", "ppm", "antenna", "lo_offset", "clock"}
    for name in _registry.ls():
        try:
            caps = pysdrlib.capabilities(name)
        except Exception:   # (a driver whose library is not here)
            continue
        for key, setting in caps.settings.items():
            assert setting.group in controls.GROUPS, f"{name}: setting {key!r} is in group {setting.group!r}, not one of {controls.GROUPS}"
            if setting.when is not None:
                target = setting.when[0]
                assert target in keys or (target.startswith("set:") and target[4:] in caps.settings), \
                    f"{name}: setting {key!r} depends on {target!r}, which is no control"


# ---------------------------------------------------------------- no new chains on strings
# if/elif chains of three or more on one value against text, as at 1.x of this check: a table or an enum does it. New ones
# go in a table (`controls._SETTERS`, `units.GainMode`); these are the ones there were
CHAINS_THERE_WERE = {"choose.py", "remote/cli.py", "air/process.py"}


def _chains(tree):
    inner, found = set(), []
    for node in ast.walk(tree):
        if isinstance(node, ast.Match):   # (a `match` on text is the same chain)
            texts = [c for c in node.cases if isinstance(c.pattern, ast.MatchValue) and isinstance(c.pattern.value, ast.Constant)
                     and isinstance(c.pattern.value.value, str)]
            if len(texts) >= 3:
                found.append(node.lineno)
            continue
        if not isinstance(node, ast.If) or id(node) in inner:
            continue
        subject, count, cur = None, 0, node
        while isinstance(cur, ast.If):
            test = cur.test
            ok = (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], (ast.Eq, ast.In)))
            if ok:
                right = test.comparators[0]
                texts = [right] if isinstance(right, ast.Constant) else list(getattr(right, "elts", ()) or [None])
                ok = all(isinstance(t, ast.Constant) and isinstance(t.value, str) for t in texts)
            if not ok or (subject is not None and ast.dump(test.left) != subject):
                break
            subject, count = ast.dump(test.left), count + 1
            if len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
                cur = cur.orelse[0]
                inner.add(id(cur))
            else:
                break
        if count >= 3:
            found.append(node.lineno)
    return found


def test_no_new_if_chains_on_strings():
    src = ROOT / "src" / "pysdrlib"
    new = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).as_posix()
        if rel in CHAINS_THERE_WERE:
            continue
        for line in _chains(ast.parse(path.read_text(encoding="utf-8"))):
            new.append(f"{rel}:{line}")
    assert not new, f"if/elif chains of 3+ on one string: {new}: use an enum or a look-up table"


def test_the_chain_check_sees_what_it_is_for():
    chain = "if a == 'x':\n    pass\nelif a == 'y':\n    pass\nelif a in ('z', 'w'):\n    pass\n"
    assert _chains(ast.parse(chain)) == [1]
    assert _chains(ast.parse("match a:\n    case 'x': pass\n    case 'y': pass\n    case 'z': pass\n")) == [1]
    assert _chains(ast.parse("if a == 'x':\n    pass\nelif b == 'y':\n    pass\nelif a == 'z':\n    pass\n")) == []
