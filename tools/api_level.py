"""The shape of `Device`'s public calls, hashed: what `pysdrlib.API_LEVEL` is raised for.

    python tools/api_level.py          # record the shape and the level (tests/unit/project/api_level.json)

tests/unit/project/test_api_shape.py fails when the calls changed and the recorded level is still `pysdrlib.API_LEVEL`:
raise it, then run this."""
import hashlib
import inspect
import json
import sys
from pathlib import Path

RECORD = Path(__file__).resolve().parent.parent / "tests" / "unit" / "project" / "api_level.json"


def _keywords(call):
    try:
        return [p for p in inspect.signature(call).parameters if p != "self"]
    except (TypeError, ValueError):
        return []


def shape() -> dict:
    """{name: its keywords, in order} for every public call and property of `Device`; "@Class": the fields of the data
    classes a program reads; "module.call": the calls of the modules a program imports (`pysdrlib._surface` says which)"""
    import dataclasses
    import pysdrlib
    from pysdrlib.base.device import Device
    out = {}
    for name in sorted(dir(Device)):
        if name.startswith("_"):
            continue
        member = inspect.getattr_static(Device, name)
        if isinstance(member, property):
            out[name] = None
        elif callable(getattr(Device, name)):
            out[name] = _keywords(getattr(Device, name))
    for name, target in sorted(pysdrlib._surface().items()):
        if inspect.ismodule(target):
            for call in sorted(getattr(target, "__all__", None) or [n for n in dir(target) if not n.startswith("_")]):
                member = getattr(target, call, None)
                if inspect.isfunction(member) and member.__module__.startswith("pysdrlib"):   # (not an import of the standard library's, whose arguments change with Python)
                    out[f"{name}.{call}"] = _keywords(member)
        elif dataclasses.is_dataclass(target):
            out[f"@{name}"] = [f.name for f in dataclasses.fields(target)]
    return out


def digest(calls: dict | None = None) -> str:
    return hashlib.sha1(json.dumps(shape() if calls is None else calls, sort_keys=True).encode()).hexdigest()


def main() -> int:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
    import pysdrlib
    calls = shape()
    RECORD.write_text(json.dumps({"level": pysdrlib.API_LEVEL, "digest": digest(calls), "calls": calls}, indent=1, sort_keys=True) + "\n")
    print(f"API level {pysdrlib.API_LEVEL}: {len(calls)} calls recorded in {RECORD.relative_to(RECORD.parents[3])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
