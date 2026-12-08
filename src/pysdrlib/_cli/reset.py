"""`pysdrlib reset`: a USB reset of a stuck radio, as if it were unplugged and plugged in again (Linux)

    $ pysdrlib reset b210@31B92DD
    reset b210 31B92DD on USB 4-1
    b210 31B92DD answers again

A radio stuck after a program streaming from it died (a B210 is the usual one) is still on the USB bus, but its driver
doesn't list it: `pysdrlib ls` shows it under "on USB, not usable". TARGET is a driver, `driver@serial`, or the USB
port `ls` shows (as "4-1"). A radio a process has open is not reset unless --force (that program loses it).
"""
import sys
import time

from .. import devices, err, settings


def add_arguments(sub):
    p = sub.add_parser("reset", help="USB-reset a stuck radio (Linux)",
                       description="Reset a radio on the USB bus, as if unplugged and plugged in again: it brings back one that "
                                   "stopped answering (`pysdrlib ls` lists it under \"on USB, not usable\").")
    p.add_argument("target", help='a driver, "driver@serial", or a USB port as `ls` shows it ("4-1")')
    p.add_argument("--force", action="store_true", help="reset it even though a program has it open (that program loses it)")


def run(args):
    try:
        unit = devices.reset_usb(args.target, force=args.force)
    except err.Error as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    name = f"{unit['driver']} {unit['serial'] or ''}".strip()
    print(f"reset {name} on USB {unit['path']}")
    time.sleep(settings.reset.SETTLE)
    found = [i for i in devices.find(unit["driver"]) if not unit["serial"] or str(i.serial).lower() == unit["serial"].lower()]
    print(f"{name} answers again" if found else f"{name} doesn't answer yet: unplug it and plug it back in")
    return 0 if found else 1
