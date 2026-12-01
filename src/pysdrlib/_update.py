"""`pysdrlib update`: install the latest release of pysdrlib, or say that this is it

    pysdrlib update                 # also `python -m pysdrlib update`

It asks the pip of the Python it runs under, so pip's own settings (index, proxy) apply, and keeps the `remote` extra if
its packages are installed. A copy installed from source (a checkout, a git URL, PYTHONPATH) is left alone. It builds no
vendor library and restarts nothing: it ends by listing the libraries (see `pysdrlib build`), and a running server keeps
the old version until it is restarted.
"""
import json
import subprocess
import sys
from importlib import metadata
from pathlib import Path

from . import __version__


def add_arguments(sub):
    """Add the `update` command to the `pysdrlib` command's subparsers"""
    sub.add_parser("update", help="update pysdrlib to the latest release", description=__doc__.split("\n\n")[0])


def _installed_from_source():
    """Where this copy of pysdrlib came from if not from a package index, else None"""
    here = Path(__file__).resolve().parent
    try:
        dist = metadata.distribution("pysdrlib")
    except metadata.PackageNotFoundError:
        return str(here)
    direct = dist.read_text("direct_url.json")   # pip writes it for what was installed from a path or URL
    if direct:
        return json.loads(direct)["url"]
    if Path(dist.locate_file("pysdrlib")).resolve() != here:   # another copy is imported than the one installed
        return str(here)
    return None


def _extras() -> str:
    """`[remote]` if its packages are installed, so that an update keeps them up with the new release"""
    try:
        metadata.version("pyzmq"), metadata.version("zeroconf")
    except metadata.PackageNotFoundError:
        return ""
    return "[remote]"


def _pip(*args, **kwargs):
    return subprocess.run([sys.executable, "-m", "pip", *args], text=True, **kwargs)


def run(args) -> int:
    """`pysdrlib update`: returns the exit status"""
    source = _installed_from_source()
    if source:
        print(f"error: pysdrlib {__version__} was installed from {source}, not from a package index: update it there",
              file=sys.stderr)
        return 1
    # what pip would install: nothing when this is the latest
    asked = _pip("install", "--dry-run", "--upgrade", "--no-deps", "--quiet", "--report", "-", "pysdrlib", capture_output=True)
    if asked.returncode:
        print(f"{asked.stderr.strip()}\nerror: pip could not look for the latest pysdrlib", file=sys.stderr)
        return 1
    found = json.loads(asked.stdout)["install"]
    if not found:
        print(f"pysdrlib {__version__} is already the latest version")
        return 0
    latest = found[0]["metadata"]["version"]
    print(f"updating pysdrlib {__version__} -> {latest} ...", flush=True)
    if _pip("install", "--upgrade", f"pysdrlib{_extras()}=={latest}").returncode:
        print(f"error: pip could not install pysdrlib {latest}", file=sys.stderr)
        return 1
    print(f"updated pysdrlib {__version__} -> {latest}; restart what is running it (a server, for one)", flush=True)
    subprocess.run([sys.executable, "-m", "pysdrlib", "build"])   # a new process: the new release says what is stale
    return 0
