"""`pysdrlib ls`: the radios attached to this machine, and the drivers

    $ pysdrlib ls
    DRIVER    SERIAL    RADIO
    <driver>  <serial>  <its label>
    drivers: <driver>, ..., <family> (<driver>, <driver>)

DRIVER is the name to open the radio by (`pysdrlib.open("<driver>@<serial>")`). No radio is opened and nothing is looked for
on a network; simulated devices are not listed.
"""
import sys
import warnings

from .. import devices


def radio_table(radios) -> list:
    """The lines of a table of radios, with its header. radios: (driver, serial or None, label) of each"""
    rows = [("DRIVER", "SERIAL", "RADIO"), *((driver, serial or "-", label) for driver, serial, label in radios)]
    widths = [max(len(row[i]) for row in rows) for i in range(2)]
    return [f"{driver:<{widths[0]}}  {serial:<{widths[1]}}  {label}" for driver, serial, label in rows]

def drivers_line(names) -> str:
    return f"drivers: {devices.describe_drivers(names)}"

def add_arguments(sub):
    sub.add_parser("ls", help="list the radios attached to this machine, and the drivers",
                   description="List the radios attached to this machine and the drivers. Opens no radio, probes no network.")

def run(args):
    with warnings.catch_warnings(record=True) as warned:   # (a library built from older sources, say: one plain line)
        warnings.simplefilter("default")
        found = devices.find()
    for warning in dict.fromkeys(str(w.message) for w in warned):
        print(f"warning: {warning}", file=sys.stderr)
    print("\n".join(radio_table((i.driver, i.serial, i.label) for i in found)) if found else "no radios found")
    unbuilt = devices.unbuilt()
    if unbuilt:
        print(f"not looked for, library missing (`pysdrlib build`): {', '.join(unbuilt)}")
    print(drivers_line(devices.ls()))
    return 0
