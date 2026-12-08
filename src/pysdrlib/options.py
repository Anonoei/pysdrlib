"""The command line options that name a radio and open it, for a command of your own: `pysdrlib record` uses them

    ap = argparse.ArgumentParser()
    options.add_device_args(ap, "--radio")            # --radio, --serial, --label, --init, --arg
    ap.add_argument("--gain", type=units.parse_gain)  # 0.5, 30dB, auto or auto-snr, as set_rx_gain takes it
    args = ap.parse_args()
    with options.open_device(args, args.radio) as sdr:
        ...

A radio is a driver name or a target (`pysdrlib.targets`), or is chosen by `--serial` / `--label` among those attached
(as `pysdrlib.open` chooses one: `devices.open_here`).
`--remote SERVER` says the radio is on a server: `--remote radiohost <driver>-0` is "radiohost/<driver>-0".
A device a server already hosts ("radiohost/<driver>-0") comes back attached as a viewer: `claim()` it to control it, and
`close()` leaves it hosted. A type there ("radiohost/<driver>") is opened, and `close()` removes it.
`add_record_command` gives a command of your own the whole of `pysdrlib record` as a subcommand:

    sub = ap.add_subparsers(required=True)
    options.add_record_command(sub)
    args = ap.parse_args()          # prog record <driver> -o out.sigmf -t 10
    raise SystemExit(args.run(args))

`parse_setting` reads the KEY=VALUE of `--init`, `--arg` and a command's own settings.
"""
from . import devices, err, targets, units

__all__ = ["add_record_command", "add_device_args", "add_settings_args", "open_device", "parse_value", "parse_setting"]

# Arguments that are names, never quantities: "5G" is a stream's name, not 5e9
_TEXT_KEYS = ("serial", "serial_number", "addr", "name", "path", "tx_path", "host", "args", "label", "air", "set_ports")

def _number(text):
    """'100e6', '100M', '100 MHz' -> 100000000.0, '16' -> 16, anything else stays a string"""
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return units.parse_hz(text)
    except ValueError:
        return text

def parse_value(text: str):
    """A command line value: a number (with units' prefixes), true/false, none, or the text"""
    lower = text.strip().lower()
    if lower in ("true", "false"):
        return lower == "true"
    if lower == "none":
        return None
    return _number(text)

def parse_setting(item: str):
    """"KEY=VALUE" -> (key, value); a name (serial, path, an antenna...) stays text. ValueError on anything else"""
    key, eq, value = item.partition("=")
    if not eq:
        raise ValueError(f"expected KEY=VALUE, got {item!r}")
    key = key.strip()
    if (key in _TEXT_KEYS or "antenna" in key or "port_name" in key) and value.strip().lower() != "none":
        return key, value.strip()   # text, even when it is all digits ("00000001")
    return key, parse_value(value)

def add_device_args(parser, flag: str | None = None, dest: str = "device", settings: bool = True,
                    help: str | None = None):
    """Add the options that name a radio. flag: the option for the driver or target ("--radio"; None: an optional
    positional); dest: where it goes in the namespace; settings: `--init` and `--arg` too; help: that option's help text,
    where the command says more (a default of its own)"""
    help = help or ("a driver as `pysdrlib ls` shows it (DRIVER, DRIVER@SERIAL) or a radio on a server (HOST/DRIVER); "
                    "optional with --serial or --label")
    if flag is None:
        parser.add_argument(dest, nargs="?", help=help)
    else:
        parser.add_argument(flag, dest=dest, help=help)
    parser.add_argument("--remote", metavar="SERVER",
                        help="a pysdrlib server (host, host:port or an endpoint) the radio is on")
    parser.add_argument("--serial", help="open the unit with this serial number")
    parser.add_argument("--label", help="open a unit whose label contains this")
    if settings:
        add_settings_args(parser)

def add_settings_args(parser):
    """`--init` and `--arg`: what a radio is constructed and opened with"""
    parser.add_argument("--init", action="append", default=[], metavar="KEY=VALUE",
                        help="device constructor argument (repeatable)")
    parser.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE",
                        help="argument to the device's open(), e.g. path=cap.sigmf for `file`, host=... for `tcpiq` (repeatable)")

def add_record_command(sub):
    """Add `record`, with the options of `pysdrlib record`, to a command's subparsers (`add_subparsers`). -> its parser.
    `args.run(args)` of what it parses records: it returns the exit status, and exits saying why on an error"""
    from ._cli import record   # (which uses this module)
    parser = record.add_arguments(sub)
    parser.set_defaults(run=record.run)
    return parser

def _open_on_server(t, serial, label, init, open_args):
    """The radio the target `t` names on its server: one it hosts (attached to, as a viewer), or one of a type, opened
    there with `--init` and `--arg` as one here would be"""
    try:
        from .remote import Client, RemoteDevice
    except ImportError as e:
        raise SystemExit(f"error: a radio on a server needs pyzmq (pip install pysdrlib[remote]): {e}")
    if t.device is None and serial is None and label is None:
        raise SystemExit("error: name a radio on the server (server/TYPE or server/ID), or give --serial or --label")
    if label is not None:
        if init or open_args:
            raise SystemExit("error: --init and --arg don't go with --label on a server")
        return devices.open(targets.format_target(t.server, t.device), serial, label=label)
    with Client(t.server) as client:
        hosted, types = [d["id"] for d in client.list()], client.types()
    if t.device is not None and devices.accepts(t.device, types) and t.device not in hosted:
        dev = RemoteDevice(t.server, t.device, serial=serial, init_kwargs=init)
        dev.open(**open_args)
        return dev
    if init or open_args:
        raise SystemExit("error: --init and --arg are for opening a radio: name a type, not a hosted device")
    if t.device is None:
        return devices.open(targets.format_target(t.server, None), serial)
    if t.device in hosted and serial is not None:
        raise SystemExit(f"error: {t.device} is one radio already: not with --serial")
    return devices.open(targets.format_target(t.server, t.device))   # (neither hosted nor a type: says what there is)

def open_device(args, name: str | None):
    """The radio the options of `add_device_args` name, opened. name: the driver or target given (the namespace's `dest`).
    Exits, saying why, when they name none"""
    try:
        init = dict(parse_setting(i) for i in getattr(args, "init", ()))
        open_args = dict(parse_setting(a) for a in getattr(args, "arg", ()))
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    serial, label = args.serial, args.label
    remote = getattr(args, "remote", None)
    if remote is not None:
        if targets.is_target(name) and "/" in name:
            raise SystemExit("error: with --remote, name the radio on that server, not a target")
        device, _, unit = (name or "").partition("@")
        try:
            t = targets.Target(targets.endpoint(remote), device or None)
        except ValueError as e:
            raise SystemExit(f"error: --remote: {e}")
        return _open_on_server(t, serial if serial is not None else unit or None, label, init, open_args)
    if targets.is_target(name):
        if name.startswith("tcpiq://"):
            if label is not None:
                raise SystemExit("error: --label chooses a radio: not with tcpiq://")
            if serial is not None:
                raise SystemExit("error: --serial chooses a unit: not with tcpiq://")
            open_args = {**targets.parse_tcpiq(name), **open_args}
            name = "tcpiq"
        else:
            t = targets.parse_target(name)
            serial = serial if serial is not None else t.serial
            if t.server is not None:
                return _open_on_server(t, serial, label, init, open_args)
            name = t.device
    if label is None and name is None and serial is None:
        raise SystemExit("error: give a device type, or --serial or --label to choose a radio")
    try:
        return devices.open_here(name, serial, label=label, init=init, open_args=open_args)
    except err.NoDevice as e:
        raise SystemExit(f"error: {e}")
