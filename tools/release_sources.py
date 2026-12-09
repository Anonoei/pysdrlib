"""Attach the source of the libraries a release's wheels carry (libusb, LGPL) to the GitHub release.

Each wheel holds `pysdrlib/_libs/licenses/<name>/SOURCE`, written by tools/bundle.py: the URL of the source it was built
from (a `sha256` line follows it, where the build pinned one). Linux and Windows wheels may carry different versions.

    python tools/release_sources.py TAG DIR [--dry-run]    # DIR: the wheels (*.whl); downloads and uploads to TAG
"""
import argparse
import hashlib
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

# Whose source a release offers: libusb is LGPL. Boost (BSL) and the rest need none, and Boost's is large
COPYLEFT = ("libusb",)


def wanted(wheels) -> dict:
    """{URL: sha256 or None} of every source the wheels name"""
    found = {}
    for wheel in wheels:
        with zipfile.ZipFile(wheel) as z:
            for name in z.namelist():
                if any(name.endswith(f"/licenses/{lib}/SOURCE") for lib in COPYLEFT):
                    lines = z.read(name).decode().split()
                    sha = lines[lines.index("sha256") + 1] if "sha256" in lines else None
                    found.setdefault(lines[0], sha)
    return found


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("tag")
    parser.add_argument("wheels", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    wheels = sorted(args.wheels.glob("*.whl"))
    if not wheels:
        sys.exit(f"error: no wheels in {args.wheels}")
    found = wanted(wheels)
    if not found:
        sys.exit("error: no wheel names a source (licenses/*/SOURCE)")
    out = args.wheels / "sources"
    out.mkdir(exist_ok=True)
    files = []
    for url, sha in sorted(found.items()):
        path = out / url.rsplit("/", 1)[1]
        print(f"{url}  {sha or '(no hash pinned)'}")
        if not args.dry_run:
            with urllib.request.urlopen(url, timeout=120) as r:
                path.write_bytes(r.read())
            if sha and hashlib.sha256(path.read_bytes()).hexdigest() != sha:
                sys.exit(f"error: {path.name} does not match its pinned sha256")
        files.append(str(path))
    if not args.dry_run:
        subprocess.run(["gh", "release", "upload", args.tag, "--clobber", *files], check=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
