"""`pysdrlib ls`: the radios attached to this machine

    $ pysdrlib ls
    DRIVER    SERIAL    RADIO
    <driver>  <serial>  <its label>
    on USB, not usable:
      <driver>  <serial>  <port>: <why>

DRIVER is the name to open the radio by (`pysdrlib.open("<driver>@<serial>")`). No radio is opened and nothing is looked for
on a network; simulated devices are not listed. "On USB, not usable" (Linux) lists a radio on the USB bus that no driver
answered for: its library isn't built, this user may not open it, or it is open in another program or stuck
(`devices.unanswered`).
"""
import sys
import warnings

from .. import devices


def radio_table(radios) -> list:
    """The lines of a table of radios, with its header. radios: (driver, serial or None, label) of each"""
    rows = [("DRIVER", "SERIAL", "RADIO"), *((driver, serial or "-", label) for driver, serial, label in radios)]
    widths = [max(len(row[i]) for row in rows) for i in range(2)]
    return [f"{driver:<{widths[0]}}  {serial:<{widths[1]}}  {label}" for driver, serial, label in rows]

def add_arguments(sub):
    sub.add_parser("ls", help="list the radios attached to this machine",
                   description="List the radios attached to this machine. Opens no radio, probes no network.")

def run(args):
    with warnings.catch_warnings(record=True) as warned:   # (a library built from older sources, say: one plain line)
        warnings.simplefilter("default")
        found = devices.find()
    for warning in dict.fromkeys(str(w.message) for w in warned):
        print(f"warning: {warning}", file=sys.stderr)
    print("\n".join(radio_table((i.driver, i.serial, i.label) for i in found)) if found else "no radios found")
    if not found:
        from .. import udev
        if sys.platform.startswith("linux") and not udev.RULES_FILE.is_file():
            print("  no udev rules, so USB radios open only as root: `pysdrlib udev --install`")
        print("  no hardware? `pysdrlib record sim -o test.sigmf -t 1` records a simulated radio; `pysdrlib info` checks the setup")
    silent = devices.unanswered(found)
    if silent:
        print("on USB, not usable:")
        for line in radio_table((u["driver"], u["serial"], f"{u['path']}: {u['reason']}") for u in silent)[1:]:
            print(f"  {line}")
    unbuilt = [n for n in devices.unbuilt() if not any((devices.family_of(u["driver"]) or u["driver"]) == n for u in silent)]
    if unbuilt:
        print(f"not looked for, library missing (`pysdrlib build`): {', '.join(unbuilt)}")
    return 0
