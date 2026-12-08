"""`pysdrlib ls`: the radios attached to this machine (and with `--servers`, those of pysdrlib servers)

    $ pysdrlib ls
    DRIVER    SERIAL    RADIO
    <driver>  <serial>  <its label>
    on USB, not usable:
      <driver>  <serial>  <port>: <why>

DRIVER is the name to open the radio by (`pysdrlib.open("<driver>@<serial>")`). No radio is opened and nothing is looked for
on a network; simulated devices are not listed. "On USB, not usable" (Linux) lists a radio on the USB bus that no driver
answered for: its library isn't built, this user may not open it, or it is open in another program or stuck
(`devices.unanswered`).

`--servers radiohost lab:5556` (or `--servers` alone: `$PYSDRLIB_SERVERS`) also lists what each server has: the radios it
hosts, those attached to it, and the kinds it can open, each with the target that opens it (`Radio.describe`).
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
    p = sub.add_parser("ls", help="list the radios attached to this machine (and on servers)",
                       description="List the radios attached to this machine. Opens no radio, and probes no network "
                                   "unless given --servers.")
    p.add_argument("--servers", nargs="*", metavar="SERVER",
                   help="also list what these pysdrlib servers have (none given: $PYSDRLIB_SERVERS)")

def server_lines(servers, timeout=2.0) -> list:
    """The lines listing what each of `servers` has, with the target of each (one not answering says so)"""
    from .. import targets
    addresses = targets.servers(servers if servers else None)
    if not addresses:
        return [f"no servers: name them, or set ${targets.SERVERS_ENV}"]
    errors = []
    found = targets.discover(addresses, local=False, timeout=timeout, errors=errors)
    down = dict(errors)
    lines = []
    for address in addresses:
        where = targets.short(address)
        if address in down:
            lines.append(f"{where}: not answering ({down[address]})")
            continue
        radios = [r for r in found if r.server == address]
        lines.append(f"{where}:" if radios else f"{where}: nothing")
        rows = [("TARGET", "RADIO"), *((r.target, r.describe()) for r in radios)]
        width = max(len(t) for t, _ in rows)
        lines += [f"  {t:<{width}}  {d}" for t, d in rows]
    return lines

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
    if getattr(args, "servers", None) is not None:
        try:
            print("\n".join(server_lines(args.servers)))
        except (ImportError, ValueError) as e:
            raise SystemExit(f"error: {e}")
    return 0
