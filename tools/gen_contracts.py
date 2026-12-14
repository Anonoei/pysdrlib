#!/usr/bin/env python3
"""Which `Device` calls block, which errors they raise and which values they clamp, read from the code.

    python tools/gen_contracts.py            # writes docs/guide/contracts.md
    python tools/gen_contracts.py --check    # exits 1 if that file is not what the code says now

Each public method of `Device` (and the module functions of `base/sweep.py`, `gainsearch.py` and `loopback.py` it calls) is read as a syntax tree: the
errors it raises itself (`raise err.X`), the calls it makes to other methods of the class, and what marks a wait (a
`timeout` argument, `time.sleep`, waiting on a queue) or a clamp (`_within`, `_clamp_gain`, `_invalid`). Following
the calls gives what a call can do through the others. What a driver's own hooks do is not followed: the table is what
the generic code promises, and a driver's page says more.
"""
import argparse
import ast
import inspect
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
OUT = ROOT / "docs" / "guide" / "contracts.md"

# Calls that wait for something (the radio, a queue, another thread): by the name they are called by
WAITS = {"_rx_wait", "_tx_drain", "_wait_until", "wait", "join", "wait_for", "sleep"}
# Calls that hold a value to what the radio can do: a warning, or with `strict` an error
CLAMPS = {"_within", "_clamp_gain", "_invalid", "_clamp_rate", "_clamp_freq"}
# Clamping is a setter's: a `read` that retunes through gain tracking is not a call that holds a value
SETTERS = ("set_", "initialize", "sweep", "find_gain", "add_rx", "start_")
# What the table calls the groups, by the mixin that holds the method
GROUPS = {"_Tuning": "Tuning", "_Gain": "Gain", "_Controls": "Controls and sensors", "_Info": "Information",
          "_Stream": "Receiving and transmitting", "_Events": "Events", "Device": "Opening, closing and starting"}


def _tree(fn):
    try:
        return ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
    except (OSError, TypeError, SyntaxError):
        return None


class Facts:
    """What one function does by itself: errors raised, names called (on `self`, `dev` or a module), waits, clamps"""

    def __init__(self, fn, errors):
        node = _tree(fn)
        self.raises, self.calls, self.waits, self.clamps = set(), set(), False, False
        self.timeout = False
        if node is None:
            return
        self.timeout = any(a.arg == "timeout" for a in node.args.args + node.args.kwonlyargs)
        skip = set()   # the errors a function catches or tests for are not ones it raises
        for n in ast.walk(node):
            if isinstance(n, ast.ExceptHandler) and n.type is not None:
                skip |= {id(m) for m in ast.walk(n.type)}
            elif isinstance(n, ast.Call) and getattr(n.func, "id", None) == "isinstance":
                skip |= {id(m) for m in ast.walk(n)}
        for n in ast.walk(node):
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "err":
                if n.attr in errors and id(n) not in skip:
                    self.raises.add(n.attr)
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                name, owner = n.func.attr, getattr(n.func.value, "id", None)
                self.waits |= name in WAITS
                self.clamps |= name in CLAMPS
                if owner in ("self", "dev", "sdr"):
                    self.calls.add(name)
                elif owner in ("_capture", "_sweep", "_gainsearch", "_loopback"):
                    self.calls.add(f"capture.{name}")
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name):
                self.clamps |= n.func.id in CLAMPS
                self.calls.add(f"capture.{n.func.id}")   # (a module function of capture calling its neighbours)


def analyse():
    from pysdrlib import err
    from pysdrlib.base import gainsearch, loopback, sweep
    from pysdrlib.base.device import Device
    errors = {n for n, c in vars(err).items() if inspect.isclass(c) and issubclass(c, err.Error)}
    # the hooks a driver defines (after the marker in `_device_hooks`) are not followed
    src = inspect.getsource(sys.modules[Device._Hooks.__module__] if hasattr(Device, "_Hooks") else
                            sys.modules["pysdrlib.base._device_hooks"])
    hooks_from = src.index("Defined in child classes")
    from pysdrlib.base import _device_hooks
    hook_names = {n for n, f in vars(_device_hooks._Hooks).items() if inspect.isfunction(f)
                  and inspect.getsourcelines(f)[1] > src[:hooks_from].count("\n") + 1}
    nodes, group = {}, {}
    for cls in reversed(Device.__mro__):
        if cls is object:
            continue
        for name, f in vars(cls).items():
            if inspect.isfunction(f) and name not in hook_names:
                nodes[name] = Facts(f, errors)
                group[name] = GROUPS.get(cls.__name__, cls.__name__)
    for module in (sweep, gainsearch, loopback):
        for name, f in vars(module).items():
            if inspect.isfunction(f) and f.__module__ == module.__name__:
                nodes[f"capture.{name}"] = Facts(f, errors)
    reach = {}

    def close(name, seen=()):
        if name in reach:
            return reach[name]
        f = nodes[name]
        out = {"raises": set(f.raises), "waits": f.waits, "clamps": f.clamps, "timeout": f.timeout}
        for call in f.calls:
            if call in nodes and call not in seen and call != name:
                sub = close(call, (*seen, name))
                out["raises"] |= sub["raises"]
                out["waits"] |= sub["waits"]
                out["clamps"] |= sub["clamps"]
                out["timeout"] |= sub["timeout"]
        reach[name] = out
        return out

    rows = []
    for name in sorted(nodes):
        if name.startswith("_") or name not in group:
            continue
        rows.append((group[name], name, close(name), inspect.signature(getattr(Device, name))))
    order = list(GROUPS.values())
    return sorted(rows, key=lambda r: (order.index(r[0]) if r[0] in order else len(order), r[1]))


def render(rows):
    out = ["# Contracts: what blocks, raises and clamps", "",
           "<!-- generated by tools/gen_contracts.py from the code: do not edit -->", "",
           "Each call of `Device` below, as the generic code behaves (a driver's page says what it adds):", "",
           "- **Waits**: the call can take longer than the radio's own response. The argument that decides it is named",
           "  (`timeout`: how long; `flush`, `drain`, `after_queued`: the call waits for the stream or the queue when it is",
           "  true); \"yes\" is a wait on the stream, a queue or the clock that no argument shortens.",
           "- **Raises**: the pysdrlib errors the generic code can raise, through the calls it makes. `NotOpen` is every call",
           "  made before `open`, and `NotSupported` one the radio lacks (`sdr.caps`); `InvalidValue` a value, channel or direction that is not one. A radio",
           "  may raise more.",
           "- **Clamps**: a value out of range is held to the radio's range with a warning (`warn.InvalidValue`). With",
           "  `sdr.strict` (`open(strict=True)`, `PYSDRLIB_STRICT=1`) the same call raises `InvalidValue` instead.", ""]
    section = None
    for grp, name, r, sig in rows:
        if grp != section:
            section = grp
            out += ["", f"## {grp}", "", "| Call | Waits | Raises | Clamps |", "| --- | --- | --- | --- |"]
        given = [f"`{n}`" for n in ("timeout", "flush", "drain", "after_queued") if n in sig.parameters]
        waits = (" / ".join(given) if given and (r["timeout"] or r["waits"] or "timeout" not in sig.parameters)
                 else "yes" if r["waits"] else "")
        raises = ", ".join(f"`{e}`" for e in sorted(r["raises"] - {"Error"}))
        out.append(f"| `{name}` | {waits} | {raises} | {'yes' if r['clamps'] and name.startswith(SETTERS) else ''} |")
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if docs/guide/contracts.md is out of date")
    a = ap.parse_args(argv)
    text = render(analyse())
    if a.check:
        if not OUT.exists() or OUT.read_text() != text:
            print("docs/guide/contracts.md is out of date: python tools/gen_contracts.py", file=sys.stderr)
            return 1
        return 0
    OUT.write_text(text)
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
