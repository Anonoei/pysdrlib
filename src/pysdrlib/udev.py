"""`pysdrlib udev`: the rules that let a user open a USB radio on Linux

    pysdrlib udev                                     # print them
    pysdrlib udev | sudo tee /etc/udev/rules.d/60-pysdrlib.rules
    pysdrlib udev --install                           # write that file and reload udev (asks sudo for it)
    pysdrlib udev --install --group plugdev           # for services and SSH logins: members of a group

Without a rule a USB radio can be opened only as root. The rules grant whoever is logged in at the machine (`uaccess`);
`--group` grants a group instead of that, which a service or an SSH login needs. Replug the radio afterwards. In a
container the rules go on the host. Writing the file takes root: `--install` run as another user runs itself again
through sudo, with this Python (a virtual environment's `pysdrlib` is seldom on root's PATH), after saying so.
"""
import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from ._ext import build

__all__ = ["radios", "rules"]

RULES_FILE = Path("/etc/udev/rules.d/60-pysdrlib.rules")   # before 70-uaccess.rules, which acts on the tag

def radios() -> list:
    """(what it is, vendor id, product pattern or None) of every driver's USB radios: `UDEV` of its `_ext` module"""
    found = []
    for driver in build.libraries():
        found += getattr(importlib.import_module(f"pysdrlib._ext.{driver}"), "UDEV", ())
    return found

def rules(group: str | None = None) -> str:
    """The rules file's text. group: grant members of it, rather than whoever is logged in"""
    access = f'MODE="0660", GROUP="{group}"' if group else 'MODE="0660", TAG+="uaccess"'
    lines = ["# USB radios (pysdrlib udev)"]
    for name, vendor, product in radios():
        match = f'SUBSYSTEM=="usb", ATTRS{{idVendor}}=="{vendor}"'
        if product:
            match += f', ATTRS{{idProduct}}=="{product}"'
        lines += [f"# {name}", f"{match}, {access}"]
    return "\n".join(lines) + "\n"

def add_arguments(sub):
    """Add the `udev` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("udev", help="print or install the udev rules USB radios need (Linux)",
                       description=__doc__.split("\n\n")[0])
    p.add_argument("--install", action="store_true", help=f"write {RULES_FILE} and reload udev (needs root)")
    p.add_argument("--group", help="grant this group, not whoever is logged in (services, SSH)")

def run(args, path: Path | None = None) -> int:
    """`pysdrlib udev`: returns the exit status"""
    path = path or RULES_FILE
    if args.group is not None and not args.group.replace("-", "").replace("_", "").isalnum():
        print(f"error: not a group name: {args.group!r}", file=sys.stderr)
        return 2
    text = rules(args.group)
    if not args.install:
        print(text, end="")
        return 0
    if not sys.platform.startswith("linux"):
        print("error: udev rules are for Linux", file=sys.stderr)
        return 1
    if path == RULES_FILE and os.geteuid() != 0 and shutil.which("sudo"):
        command = [sys.executable, "-m", "pysdrlib", "udev", "--install"] + (["--group", args.group] if args.group else [])
        print(f"writing {path} takes root: sudo {' '.join(command)}", flush=True)
        return subprocess.run(["sudo", *command]).returncode
    try:
        path.write_text(text)
    except OSError as exc:
        print(f"error: cannot write {path} ({exc.strerror}): run this with sudo, or\n"
              f"  pysdrlib udev | sudo tee {path}", file=sys.stderr)
        return 1
    print(f"wrote {path}")
    try:
        subprocess.run(["udevadm", "control", "--reload-rules"], check=True)
        subprocess.run(["udevadm", "trigger", "--subsystem-match=usb"], check=True)
        print("reloaded udev; replug the radio")
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"could not reload udev ({exc}): reboot, or replug the radio after reloading it yourself")
    return 0
