"""The command line options that name a radio, open it and tune it, for a command of your own: `pysdrlib record` and
`pysdrlib client rx` use them, and so can a program (pyspecan, RPPS), so that every command names a radio the same way

    ap = argparse.ArgumentParser()
    options.add_device_args(ap, ("-d", "--device"))   # -d/--device, --remote, --serial, --label, --init, --arg
    options.add_tuning_args(ap)                       # --freq, --rate, --gain, --headroom, --antenna, --set
    args = ap.parse_args()
    try:
        sdr = options.open_device(args, args.device)  # ValueError for options that don't go together
        options.tune(sdr, args)                       # freq, rate, gain (auto: measured), then each --set
    except (ValueError, pysdrlib.err.Error) as e:
        raise SystemExit(f"error: {e}")

A radio is a driver name or a target (`pysdrlib.targets`), or is chosen by `--serial` / `--label` among those attached
(as `pysdrlib.open` chooses one: `devices.open_here`). Naming none opens `$PYSDRLIB_RADIO` (a driver or target), else
the first radio attached. `--remote SERVER` says the radio is on a server: `--remote radiohost <driver>-0` is
"radiohost/<driver>-0". A device a server already hosts ("radiohost/<driver>-0") comes back attached as a viewer:
`claim()` it to control it, and `close()` leaves it hosted. A type there ("radiohost/<driver>") is opened, and `close()`
removes it.

Nothing here exits: a wrong option raises `ValueError`, and opening raises what `pysdrlib.open` does (`err.NoDevice`...),
so a program with a window can use the same options. `request` reads what they ask for without opening anything:
`request(args, args.device).open(need=..., want=...)` opens it later, the way a program chooses.

`add_record_command` gives a command of your own the whole of `pysdrlib record` as a subcommand:

    sub = ap.add_subparsers(required=True)
    options.add_record_command(sub)
    args = ap.parse_args()          # prog record <driver> -o out.sigmf -t 10
    raise SystemExit(args.run(args))

`parse_setting` reads the KEY=VALUE of `--init`, `--arg` and `--set`.
"""
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import _env, devices, err, targets, units

__all__ = ["RADIO_ENV", "Request", "add_record_command", "add_device_args", "add_settings_args", "add_tuning_args",
           "antennas_for", "apply_settings", "check_tuning", "open_device", "parse_value", "parse_setting", "request", "tune"]

RADIO_ENV = targets.RADIO_ENV   # the radio a command opens when it is given none (a driver or a target)

# Arguments that are names, never quantities: "5G" is a stream's name, not 5e9
_TEXT_KEYS = ("serial", "serial_number", "addr", "name", "path", "tx_path", "host", "args", "label", "air", "set_ports")
_TRUE, _FALSE = ("true", "on", "yes"), ("false", "off", "no")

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
    """A command line value: a number (with units' prefixes), true/false (on/off, yes/no), none, or the text"""
    lower = text.strip().lower()
    if lower in _TRUE or lower in _FALSE:
        return lower in _TRUE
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

# --- naming a radio --- #
def add_device_args(parser, flag=None, dest: str = "device", settings: bool = True, help: Optional[str] = None):
    """Add the options that name a radio. flag: the option for the driver or target ("--radio", or several:
    ("-d", "--device"); None: an optional positional); dest: where it goes in the namespace; settings: `--init` and
    `--arg` too; help: that option's help text, where the command says more (a default of its own)"""
    help = help or ("a driver as `pysdrlib ls` shows it (DRIVER, DRIVER@SERIAL), a radio on a server (HOST/DRIVER, "
                    "HOST/ID, HOST/: it picks), tcpiq://HOST:PORT or udpiq://:PORT (default: $PYSDRLIB_RADIO, else the first radio "
                    "attached)")
    if flag is None:
        parser.add_argument(dest, nargs="?", help=help)
    else:
        parser.add_argument(*((flag,) if isinstance(flag, str) else flag), dest=dest, help=help)
    parser.add_argument("--remote", metavar="SERVER", action="append",
                        help="a pysdrlib server (host, host:port or an endpoint) the radio is on; given again, the radio is "
                             "the best of those servers'")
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

def _get(args, key, default=None):
    """An option's value, from a Namespace or a dict of them"""
    if isinstance(args, Mapping):
        value = args.get(key, default)
    else:
        value = getattr(args, key, default)
    return default if value is None else value

@dataclass(frozen=True)
class Request:
    """The radio the options ask for, not opened yet. target: a driver, a target string (`--remote` folded in:
    "radiohost/<driver>") or a stream URL (tcpiq://, udpiq://), None when none was named (`open` takes $PYSDRLIB_RADIO, else the first radio
    attached); serial, label: which unit; init, open_args: `--init` and `--arg`"""
    target: Optional[str] = None
    serial: Optional[str] = None
    label: Optional[str] = None
    init: dict = field(default_factory=dict)
    open_args: dict = field(default_factory=dict)

    @property
    def server(self) -> Optional[str]:
        """The server the radio is on (an endpoint, or "*" for any on the local network), None for this machine"""
        if self.target is None or targets.is_stream(self.target) or not targets.is_target(self.target):
            return None
        if self.target == "*" or self.target.startswith("*/") or targets.split_servers(self.target):
            return "*"
        return targets.parse_target(self.target).server

    @property
    def resolved(self) -> Optional[str]:
        """The target `open` would use: `target`, else what $PYSDRLIB_RADIO names (None: neither, so the first radio attached, or
        a `serial` or `label` alone). What a program shows or checks before it opens"""
        if self.target is not None:
            return self.target
        if self.serial is None and self.label is None:
            return _env.get(RADIO_ENV).strip() or None
        return None

    def open(self, *, need=None, want=None, program=None, claim=False, **kwargs):
        """The radio, opened: as `pysdrlib.open` opens it, with `need`, `want`, `program` and `claim` (and `kwargs`, for a
        server's: `transport`, `timeout`, `wire`...). `--init` and `--arg` go to the device's constructor and `open`, here
        or on a server (one opened there for this, not one it hosts already)"""
        target = self.resolved
        if targets.is_stream(target):
            if self.label is not None or self.serial is not None or need:   # (`want` is a wish: a source that is one has nothing to choose among)
                raise ValueError(f"{target} is one source: not with --serial, --label or need")
            driver, given = targets.parse_stream(target)
            return devices.open_here(driver, init=self.init, open_args={**given, **self.open_args})
        if target is not None and (target == "*" or target.startswith("*/") or targets.split_servers(target)):
            if self.init or self.open_args:
                raise ValueError("--init and --arg open a radio of a type: name its server, not */")
            return devices.open(target, self.serial, label=self.label, need=need, want=want, program=program,
                                claim=claim, **kwargs)
        serial = self.serial
        if targets.is_target(target):
            t = targets.parse_target(target)
            serial = serial if serial is not None else t.serial
            if t.server is not None:
                return _open_on_server(t, serial, self.label, self.init, self.open_args,
                                       dict(need=need, want=want, program=program, claim=claim, **kwargs))
            target = t.device
        if kwargs:
            raise TypeError(f"a radio on this machine doesn't take {', '.join(kwargs)}: they are for a server's")
        return devices.open_here(target, serial, label=self.label, need=need, want=want, init=self.init,
                                 open_args=self.open_args)

def request(args, name: Optional[str]) -> Request:
    """What the options of `add_device_args` ask for (`args`: their Namespace, or a dict of their values; `name`: the
    driver or target given, the namespace's `dest`), without opening anything. Raises ValueError saying which option is
    wrong. A `*/` target is any server's: `request(args, "*/").open(servers=["radiohost", "lab:5556"])` picks among those
    (`pysdrlib.open`'s `servers=`), and without `servers=` among those announcing themselves on the local network"""
    try:
        init = dict(parse_setting(i) for i in _get(args, "init", ()))
        open_args = dict(parse_setting(a) for a in _get(args, "arg", ()))
    except ValueError as e:
        raise ValueError(f"--init / --arg: {e}") from None
    serial, label, remote = _get(args, "serial"), _get(args, "label"), _get(args, "remote")
    name = name or None
    if isinstance(remote, str):
        remote = [remote]
    if remote:
        if targets.is_target(name) and "/" in name:
            raise ValueError("with --remote, name the radio on that server, not a target")
        device, _, unit = (name or "").partition("@")
        try:
            if len(remote) > 1:   # (the best of several servers: "a,b/<device>")
                name = ",".join(targets.endpoint(r) for r in remote) + "/" + (device or "") + (f"@{unit}" if unit else "")
            else:
                name = targets.format_target(targets.endpoint(remote[0]), device or None, unit or None)
        except ValueError as e:
            raise ValueError(f"--remote: {e}") from None
    elif targets.is_stream(name):
        targets.parse_stream(name)   # (ValueError saying what is wrong with it)
        if label is not None:
            raise ValueError(f"--label chooses a radio: not with {name}")
        if serial is not None:
            raise ValueError(f"--serial chooses a unit: not with {name}")
    elif targets.is_target(name) and not (name == "*" or name.startswith("*/") or targets.split_servers(name)):   # ("*/": a server of the local network, or of `open(servers=)`)
        targets.parse_target(name)
    return Request(name, serial, label, init, open_args)

def _open_on_server(t, serial, label, init, open_args, how):
    """The radio the target `t` names on its server: one it hosts (attached to, as a viewer), or one of a type, opened
    there with `--init` and `--arg` as one here would be"""
    if not init and not open_args:
        return devices.open(targets.format_target(t.server, t.device), serial, label=label, **how)
    if label is not None:
        raise ValueError("--init and --arg open a radio of a type: not with --label on a server")
    try:
        from .remote import Client, RemoteDevice
    except ImportError as e:
        raise ImportError(f"a radio on a server needs pyzmq (pip install pysdrlib[remote]): {e}") from e
    with Client(t.server, how.get("timeout", 5.0)) as client:
        hosted, types = [d["id"] for d in client.list()], client.types()
    if t.device is None or t.device in hosted or not devices.accepts(t.device, types):
        raise ValueError("--init and --arg are for opening a radio: name a type the server can open, not a hosted "
                         f"device (types: {devices.describe_drivers(types)})")
    how = {k: v for k, v in how.items() if v is not None and k != "claim"}
    dev = RemoteDevice(t.server, t.device, serial=serial, init_kwargs=init, **how)
    dev.open(**open_args)
    return dev

def open_device(args, name: Optional[str], **how):
    """The radio the options of `add_device_args` name, opened: `request(args, name).open(**how)` (`how`: need, want,
    program, claim...). Raises ValueError for options that don't go together, and what `pysdrlib.open` raises"""
    return request(args, name).open(**how)

# --- tuning it --- #
def add_tuning_args(parser, settings: bool = True):
    """Add the options that tune a radio to receive: `--freq`, `--rate`, `--gain`, `--headroom` and `--antenna` (and
    `--set`, a driver's own setters, with `settings`). `tune` applies them"""
    parser.add_argument("--freq", type=units.parse_hz, help="centre frequency, Hz: 433.92M")
    parser.add_argument("--rate", type=units.parse_hz, help="sample rate, samples/s: 2.4M")
    parser.add_argument("--gain", type=units.parse_gain,
                        help="receive gain: a fraction of the range (0 to 1), decibels (30dB), `auto`: the least gain "
                             "with about the best SNR for the signal there is now, or `auto-clip`: the highest gain at "
                             "which it doesn't clip")
    parser.add_argument("--headroom", type=units.parse_db, metavar="DB",
                        help="with --gain auto or auto-clip: stay this many dB below the most that doesn't clip (default: "
                             "6 where the signal comes and goes, else 0)")
    parser.add_argument("--antenna", type=_names, metavar="NAME[,NAME]",
                        help="receive antenna port, kept whatever the frequency: one for every channel, or one per "
                             "channel in order (TX/RX,RX2). Default: on each channel the port whose antenna is best at "
                             "--freq, where the radio's chains say (auto)")
    if settings:
        parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                            help="a driver's own setter, e.g. rx_lna_gain=16 or bias_t=on (repeatable)")

def _names(text: str) -> tuple:
    names = tuple(n.strip() for n in str(text).split(","))
    if not all(names):
        raise ValueError(f"antenna names separated by commas, not {text!r}")
    return names

def antennas_for(args, channels) -> dict:
    """{channel: antenna port} that `--antenna` gives `channels` ({} when it isn't given): one name for every channel,
    or one per channel in order. ValueError for another count"""
    names = _get(args, "antenna")
    if not names:
        return {}
    names = _names(names) if isinstance(names, str) else tuple(names)
    channels = tuple(channels)
    if len(names) == 1:
        names *= len(channels)
    if len(names) != len(channels):
        raise ValueError(f"--antenna names {len(names)} antennas for {len(channels)} channel(s): give one, or one per channel")
    return dict(zip(channels, names))

def check_tuning(args):
    """What is wrong with the options of `add_tuning_args`, found before a radio is opened: ValueError saying it"""
    gain, headroom = _get(args, "gain"), _get(args, "headroom")
    settings = [parse_setting(s) for s in _get(args, "set", ())]
    if headroom is not None:
        if gain not in ("auto", "auto-clip"):
            raise ValueError("--headroom goes with --gain auto or auto-clip")
        if headroom < 0:
            raise ValueError("--headroom is 0 dB or more")
    if gain in ("auto", "auto-clip"):
        for key, _ in settings:
            name = key.removeprefix("set_")
            if name.startswith("rx_") and "gain" in name:
                raise ValueError(f"--gain {gain} would overwrite --set {key}: give one or the other")

def apply_settings(dev, settings, say: Optional[Callable] = None):
    """Call each (key, value) of `settings` as `dev.set_<key>(value)` (`parse_setting` reads them from KEY=VALUE).
    say: called with a line saying what each did. ValueError for a setting the radio hasn't, or a value it refuses"""
    for key, value in settings:
        name = key if key.startswith("set_") else f"set_{key}"
        setter = getattr(dev, name, None)
        if setter is None:
            raise ValueError(f"{dev.NAME} has no setting {key!r} ({name})")
        try:
            result = setter(value)
        except (TypeError, ValueError, err.InvalidValue) as e:
            raise ValueError(f"{name}({value!r}): {e}") from e
        if say is not None:
            say(f"{name}({value}) -> {result}")

def tune(dev, args, channels=(0,), timeout: float = 5.0, say: Optional[Callable] = None) -> dict:
    """Tune an opened radio as the options of `add_tuning_args` say, on each of `channels`. One opened for this is
    `initialize`d; one a server already hosted (attached to) has only what the options give changed, controlling it for
    that (or to start it). `--gain auto` is measured last (`find_gain`, each read given `timeout` s more than it takes),
    after every `--set`. say: called with a line about each step. -> {channel: the gain fraction auto found} ({} without
    auto)"""
    check_tuning(args)
    channels = tuple(channels)
    freq, rate, gain = _get(args, "freq"), _get(args, "rate"), _get(args, "gain")
    settings = [parse_setting(s) for s in _get(args, "set", ())]
    have = dev.caps.channels.get("rx", 1)
    missing = [ch for ch in channels if ch >= have]
    if missing:
        raise ValueError(f"{dev.NAME} has {have} receive channel(s): no channel {missing[0]}")
    antennas = antennas_for(args, channels)
    for ch, name in antennas.items():
        if name != "auto" and name not in dev.rx_antennas(ch):
            ports = dev.rx_antennas(ch)
            raise ValueError(f"{dev.NAME} has no receive antenna {name!r} on channel {ch} "
                             f"({'it has ' + ', '.join(ports) if ports else 'it has just the one'})")
    auto = gain in ("auto", "auto-clip")
    fixed = None if auto else gain
    if getattr(dev, "attached", False):   # (a server's, attached to by its id)
        if dev.state["rx"] and not set(channels) <= set(dev.rx_channels):
            raise ValueError(f"{dev.id} is receiving channel(s) {','.join(map(str, dev.rx_channels))}, not "
                             f"{','.join(map(str, channels))}")
        if freq is not None or rate is not None or gain is not None or settings or antennas or not dev.state["rx"]:
            dev.claim()
        for ch in channels:
            if freq is not None:
                dev.set_rx_freq(freq, channel=ch)
            if rate is not None:
                dev.set_rx_sample_rate(rate, channel=ch)
            if fixed is not None:
                dev.set_rx_gain(fixed, channel=ch)
    else:
        dev.initialize(freq=freq, rate=rate, rx_gain=fixed)   # (channel 0; the others the same way)
        for ch in channels:
            if ch:
                dev.set_rx_freq(dev.get_rx_freq() if freq is None else freq, channel=ch)
                if dev.caps.shared.get("rate") != "device":
                    dev.set_rx_sample_rate(dev.get_rx_sample_rate(), channel=ch)
                dev.set_rx_gain(fixed, channel=ch)
    for ch, name in antennas.items():
        dev.set_rx_antenna(name, channel=ch)
    apply_settings(dev, settings, say)
    if say is not None:
        for ch in channels:
            which = f" channel {ch}:" if channels != (0,) else ":"
            wire = getattr(dev, "wire", None)
            say(f"{getattr(dev, 'id', None) or dev.NAME}{which} freq={dev.get_rx_freq(ch):,.0f} "
                f"rate={dev.get_rx_sample_rate(ch):,.0f}" + (f" wire={wire}" if wire else ""))
    if not auto:
        return {}
    from .recording import gain_timeout
    if say is not None:
        say("auto gain: measuring ...")
    found = dev.find_gain(channel=channels if len(channels) > 1 else channels[0], headroom_db=_get(args, "headroom"),
                          timeout=gain_timeout(dev, channels[0], timeout), goal="clip" if gain == "auto-clip" else "snr")
    found = found if len(channels) > 1 else {channels[0]: found}
    if say is not None:
        for ch in channels:
            which = f" channel {ch}" if channels != (0,) else ""
            say(f"auto gain{which}: {found[ch]:.2f} of the range ({dev.get_rx_gain_db(channel=ch):g} dB)")
    return found

def add_record_command(sub):
    """Add `record`, with the options of `pysdrlib record`, to a command's subparsers (`add_subparsers`). -> its parser.
    `args.run(args)` of what it parses records: it returns the exit status, and exits saying why on an error"""
    from ._cli import record   # (which uses this module)
    parser = record.add_arguments(sub)
    parser.set_defaults(run=record.run)
    return parser
