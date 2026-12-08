#!/usr/bin/env python
"""Local build helper. Dependencies, extras and tool versions live in pyproject.toml; this only runs the steps.

    python tools/builder.py -s            install the package and the dev extras (editable)
    python tools/builder.py -n NAME       generate the skeleton of a new driver (python -m pysdrlib.scaffold)
    python tools/builder.py -c            build the C++ extensions in place
    python tools/builder.py -t            run the tests
    python tools/builder.py -d            build the docs into site/ (API pages and llms files first)
    python tools/builder.py -b            build the sdist and wheel into dist/
    python tools/builder.py -v p          dry run of opening the next patch version, 0.8.0 -> 0.8.1.dev0 (add -r to do it)
    python tools/builder.py -v f          dry run of releasing it, 0.8.1.dev0 -> 0.8.1 (add -r to do it)
    python tools/builder.py -u            upload dist/ to TestPyPI (add -r for PyPI)

Releases are tagged vMAJOR.MINOR.PATCH from a GitHub release, which runs python-publish.yml.
"""
import argparse
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run(*cmd: str) -> None:
    print("Running", " ".join(cmd), flush=True)
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode:
        sys.exit(result.returncode)


def py(*cmd: str) -> None:
    run(sys.executable, "-m", *cmd)


def cmd_setup(args) -> None:
    py("pip", "install", "-e", ".[dev]")


def cmd_new_device(args) -> None:
    py("pysdrlib.scaffold", args.new_device)


def cmd_compile(args) -> None:
    py("pip", "install", "setuptools>=77", "numpy", "pybind11>=2.13")  # build_ext runs without build isolation
    run(sys.executable, "setup.py", "build_ext", "-i")


def cmd_local(args) -> None:
    py("pip", "install", "-e", ".")


def cmd_build(args) -> None:
    shutil.rmtree(ROOT / "dist", ignore_errors=True)
    py("build")
    py("twine", "check", *map(str, sorted((ROOT / "dist").glob("*"))))


def cmd_test(args) -> None:
    py("pytest", "-q", "-n", "auto")


def cmd_docs(args) -> None:
    run(sys.executable, str(ROOT / "tools" / "gen_docs.py"))      # docs/api/*.md, docs/llms.txt, docs/llms-full.txt
    py("zensical", "build", "--strict")


def cmd_version(args) -> None:
    # Between releases the version is the next one's .devN (what a server or `discover` shows of a build from dev):
    # M/m/p open it after a release (0.8.0 -> 0.8.1.dev0), f makes it the release (0.8.1.dev0 -> 0.8.1)
    bump = {"M": ["--major", "--tag", "dev"], "m": ["--minor", "--tag", "dev"], "p": ["--patch", "--tag", "dev"],
            "f": ["--tag", "final"]}[args.version]
    cmd = ["bumpver", "update", "--allow-dirty", *bump]
    if not args.run:
        cmd += ["--dry", "-n"]
    run(*cmd)


def cmd_upload(args) -> None:
    dist = sorted(map(str, (ROOT / "dist").glob("*")))
    if not dist:
        sys.exit("dist/ is empty: run with -b first")
    cmd = [sys.executable, "-m", "twine", "upload"]
    if not args.run:
        cmd += ["-r", "testpypi"]
    run(*cmd, *dist)


def main() -> None:
    parser = argparse.ArgumentParser(description="Python build helper")
    actions = parser.add_argument_group("Actions", "actions to perform, in the order listed here")
    actions.add_argument("-s", "--setup", action="store_true", help="install the package and the dev extras")
    actions.add_argument("-n", "--new-device", metavar="NAME", help="generate the skeleton of a new driver")
    actions.add_argument("-v", "--version", choices=["M", "m", "p", "f"],
                         help="open the next major, minor or patch version as .dev0, or f: make the .dev version the release (dry run without -r)")
    actions.add_argument("-c", "--compile", action="store_true", help="build the C++ extensions in place")
    actions.add_argument("-b", "--build", action="store_true", help="build the sdist and wheel")
    actions.add_argument("-l", "--local", action="store_true", help="install the package locally (editable)")
    actions.add_argument("-t", "--test", action="store_true", help="run pytest")
    actions.add_argument("-d", "--docs", action="store_true", help="generate the docs")
    actions.add_argument("-u", "--upload", action="store_true", help="upload dist/ to TestPyPI (PyPI with -r)")
    parser.add_argument("-r", "--run", action="store_true", help="perform the version bump and the upload live")
    args = parser.parse_args()

    if not any((args.setup, args.new_device, args.version, args.compile, args.build, args.local, args.test, args.docs,
                args.upload)):
        parser.print_help()
        return
    print(f"Running from '{ROOT}'!")

    steps = (
        (args.setup, cmd_setup),
        (args.new_device, cmd_new_device),
        (args.version, cmd_version),
        (args.compile, cmd_compile),
        (args.build, cmd_build),
        (args.local, cmd_local),
        (args.test, cmd_test),
        (args.docs, cmd_docs),
        (args.upload, cmd_upload),
    )
    for enabled, step in steps:
        if enabled:
            step(args)


if __name__ == "__main__":
    main()
