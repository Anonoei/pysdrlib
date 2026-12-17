"""Private names stay where they are defined, packages do not come to need each other, `base/` is the bottom layer and
one module reads the environment (docs/contributing.md, Design rules)

Checked on the source. The lists below are what broke each rule when the check was written: they only shrink. An entry
that no longer occurs fails too, so a cleanup takes its line with it.
"""
import ast
from pathlib import Path

import pysdrlib

SRC = Path(pysdrlib.__file__).resolve().parent   # the package under test: src/pysdrlib, or site-packages
SKIP = {"vendor", "_libs", "cache"}              # not ours, or built
FOREIGN = {"_asdict", "_replace", "_fields", "_exit", "_getframe", "_MEIPASS"}   # public in all but name (stdlib)

PRIVATE_IMPORTS = """
"""

PRIVATE_ACCESS = """
"""

CYCLES = """
"""

# What `base/` may import of pysdrlib: itself and the root modules that import nothing above it
BELOW_BASE = {"base", "_compat", "_env", "err", "warn", "logger", "units"}

FILES = {p.relative_to(SRC).as_posix(): ast.parse(p.read_text(encoding="utf-8"))
         for p in sorted(SRC.rglob("*.py")) if not SKIP & set(p.relative_to(SRC).parts)}


def _package(rel):
    """The package below pysdrlib a file belongs to (a root module is its own)"""
    return rel.split("/")[0].removesuffix(".py")


def _own_imports(rel, tree):
    """(module below pysdrlib as a list, the name imported from it or None) for each import of pysdrlib in a file"""
    here = rel.split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level:
                mod = here[:len(here) - node.level + 1] + (node.module.split(".") if node.module else [])
            elif node.module and node.module.split(".")[0] == "pysdrlib":
                mod = node.module.split(".")[1:]
            else:
                continue
            for a in node.names:
                yield (mod, a.name) if mod else ([a.name], None)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name.startswith("pysdrlib."):
                    yield a.name.split(".")[1:], None


def private_imports():
    """"<file> <module>[.<name>]": a private module or name of another package. The root helpers (pysdrlib._env,
    pysdrlib._ext...) are everyone's; what is private inside them is not"""
    found = set()
    for rel, tree in FILES.items():
        for mod, name in _own_imports(rel, tree):
            if mod[0] == _package(rel):
                continue
            inner = mod[1:] + ([name] if name else [])
            if any(p.startswith("_") and not p.startswith("__") for p in inner):
                found.add(f"{rel} {'.'.join(mod + ([name] if name else []))}")
    return found


def _defined(tree):
    """Every name a file defines: functions, classes, variables, attributes it sets on self or cls, slots"""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and isinstance(node.value, ast.Name) \
                and node.value.id in ("self", "cls"):
            names.add(node.attr)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__slots__" for t in node.targets):
            names.update(c.value for c in ast.walk(node.value) if isinstance(c, ast.Constant))
    return names


def _classes_in_parts():
    """{file: every name of the files its class is made of}: a class and its mixins (private classes of sibling modules,
    taken as bases) are one class, so each may use the others' names"""
    parts = {}
    for rel, tree in FILES.items():
        folder = rel.rsplit("/", 1)[0]
        from_sibling = {a.asname or a.name: f"{folder}/{n.module}.py" for n in tree.body
                        if isinstance(n, ast.ImportFrom) and n.level == 1 and n.module for a in n.names}
        for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
            mixins = [from_sibling[b.id] for b in cls.bases
                      if isinstance(b, ast.Name) and b.id.startswith("_") and b.id in from_sibling]
            if mixins:
                names = set().union(*(_defined(FILES[f]) for f in (rel, *mixins)))
                parts.update(dict.fromkeys((rel, *mixins), names))
    return parts


def private_access():
    """"<file> <name>": x._name where the file defines no _name, so x is someone else's"""
    found = set()
    whole = _classes_in_parts()
    for rel, tree in FILES.items():
        own = _defined(tree) | whole.get(rel, set()) | FOREIGN
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith("__") \
                    and node.attr not in own and not (isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")):
                # (pysdrlib._env: a root helper, not a private member)
                if not (isinstance(node.value, ast.Name) and node.value.id == "pysdrlib"):
                    found.add(f"{rel} {node.attr}")
    return found


def cycles():
    """"<package> <package>": each imports the other, at module level or inside a function"""
    needs = {}
    for rel, tree in FILES.items():
        for mod, _ in _own_imports(rel, tree):
            needs.setdefault(_package(rel), set()).add(mod[0])
    packages = {p.name for p in SRC.iterdir() if (p / "__init__.py").is_file()}
    return {f"{a} {b}" for a in packages for b in needs.get(a, ()) if a < b and b in packages and a in needs.get(b, ())}


def upward_imports():
    """"<file> <module>": something in `base/` importing from above it"""
    return {f"{rel} {mod[0]}" for rel, tree in FILES.items() if _package(rel) == "base"
            for mod, _ in _own_imports(rel, tree) if mod[0] not in BELOW_BASE}


def environment_reads():
    """"<file>:<line>": the environment read outside `_env`. Writing it (`os.environ[name] = value`, `setdefault`,
    `update`, `pop`, `del`) is left to the code a vendor library needs that from"""
    found = set()
    for rel, tree in FILES.items():
        if rel == "_env.py":
            continue
        writes = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
                writes.add(node.value)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and node.func.attr in ("setdefault", "update", "pop"):
                writes.add(node.func.value)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in ("environ", "environb", "getenv") and node not in writes \
                    and isinstance(node.value, ast.Name) and node.value.id == "os":
                found.add(f"{rel}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom) and node.module == "os" \
                    and any(a.name in ("environ", "environb", "getenv") for a in node.names):
                found.add(f"{rel}:{node.lineno}")
    return found


def _check(found, listed, what):
    listed = {line.strip() for line in listed.splitlines() if line.strip()}
    new, gone = sorted(found - listed), sorted(listed - found)
    assert not new, f"new {what} (give it a public name, or move it):\n" + "\n".join(new)
    assert not gone, f"{what} no longer there, take it off the list:\n" + "\n".join(gone)


def test_private_names_are_not_imported_across_packages():
    _check(private_imports(), PRIVATE_IMPORTS, "private imports")


def test_private_members_are_not_reached_into():
    _check(private_access(), PRIVATE_ACCESS, "private access")


def test_no_new_package_cycles():
    _check(cycles(), CYCLES, "package cycles")


def test_base_imports_nothing_above_it():
    assert not upward_imports()


def test_the_modules_below_base_stay_there():
    bad = {f"{rel} {mod[0]}" for rel, tree in FILES.items() if _package(rel) in BELOW_BASE - {"base"}
           for mod, _ in _own_imports(rel, tree) if mod[0] not in BELOW_BASE}
    assert not bad


def test_only_env_reads_the_environment():
    assert not environment_reads(), "read it through pysdrlib._env: " + ", ".join(sorted(environment_reads()))
