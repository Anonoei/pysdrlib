"""Command line for the remote server, relay and client

    pysdrlib server --lan --devices <driver1>,<driver2>       # serve the network (tcp://0.0.0.0:5555, devices 5565 on)
    pysdrlib client list                                     # this machine's server (or the one in PYSDRLIB_SERVERS)
    pysdrlib client host list
    pysdrlib client host info <driver>-0
    pysdrlib client host rx <driver> --freq 100e6 --rate 10e6 -o out.cfile -t 5
    pysdrlib client host rx --serial <serial> --program myapp -o out.cfile -t 5
    pysdrlib client host rx --need freq=433e6 --need rate=2e6 --freq 433.92e6 --rate 10e6 -o out.cfile -t 5
    pysdrlib client host rx <driver> --freq 433.92e6 --rate 2e6 --gain auto --headroom 6 -o out.sigmf -t 10
    pysdrlib client host watch <driver>-0 -o out.cfile -t 5
    pysdrlib client host rx <driver> --freq 433.92e6 --rate 2e6 -f ci8 -o capture.sigmf -t 10
    pysdrlib client host tx <driver> -i out.cfile --freq 915e6 --rate 2e6 --tx-gain 0 --tx-wire ci8
    pysdrlib client host set <driver>-0 rx_freq=101e6 rx_lna_gain=16
    pysdrlib relay host <driver>-0 --bind tcp://127.0.0.1:5556      # programs here share one connection to it

`pysdrlib record` (`pysdrlib record --help`) records from a radio attached here, with the same options.

Recordings are raw complex64 (GNU Radio `.cfile`) by default; `-f` picks another format (ci16, ci8, cu8...), and an
output ending in `.sigmf` (or `--sigmf`) records SigMF, with the rate, frequency, retunes and lost samples in its
metadata. Transmit files are raw complex64.
--rx-wire / --tx-wire choose the format samples cross the network in (native = the device's own layout).
"""
import argparse
import json
import sys

from ..base.antennas import format_antenna
from .. import units
from .. import settings as root_settings
from . import frontends, protocol, settings
from ..status import Status, short
from .. import devices as devices_mod
from .._cli import record as file_record
from .._cli.record import apply_settings
from ..options import parse_setting, parse_value


def _port_range(text):
    if text == "any":
        return "any"
    low, _, high = text.partition("-")
    if not high or not low.isdigit() or not high.isdigit() or int(low) > int(high):
        raise argparse.ArgumentTypeError("expected LOW-HIGH, e.g. 6000-6100, or any")
    return int(low), int(high)

def server_endpoints(args) -> tuple:
    """(the C2 endpoint, the device ports (low, high) or None for any) of `pysdrlib server`'s options: --lan binds every
    interface; the device ports default to a range from `settings.server.DEVICE_PORTS_AFTER` above the C2 port, three a
    device (those between are a relay's: `pysdrlib relay` binds 5556)"""
    bind = args.bind or f"tcp://{'0.0.0.0' if args.lan else '127.0.0.1'}:{root_settings.targets.PORT}"
    if args.lan and args.bind and not bind.startswith(("tcp://0.0.0.0", "tcp://[::]", "tcp://*")):
        raise SystemExit(f"error: --lan serves every interface, and --bind {args.bind} only one: give one of them")
    if args.port_range == "any":
        return bind, None
    if args.port_range:
        return bind, args.port_range
    scheme, _, rest = bind.partition("://")
    port = rest.rpartition(":")[2]
    if scheme != "tcp" or not port.isdigit():
        return bind, None
    first = int(port) + settings.server.DEVICE_PORTS_AFTER
    return bind, (first, first + 3 * args.max_devices - 1)

def add_parsers(sub):
    """Add the `server`, `relay` and `client` commands to the subparsers of the `pysdrlib` command"""
    s = sub.add_parser("server", help="host the SDRs connected to this machine")
    s.add_argument("--lan", action="store_true", help="serve the network: bind every interface (tcp://0.0.0.0:5555) and announce "
                   "this server (mDNS, as --advertise)")
    s.add_argument("--bind", help="C2 endpoint (default tcp://127.0.0.1:5555: this machine only; --lan for the network)")
    s.add_argument("--port-range", type=_port_range, help="LOW-HIGH ports for the device sockets, three a device, each taking the "
                   "lowest free (default: from 10 above the C2 port, 5565-5660 for 5555 and 32 devices), or `any` free port")
    s.add_argument("--devices", help="comma separated drivers clients may open (a family such as uhd: all of its drivers; default: all but "
                   "tcpiq, udpiq and shm, which are offered once named here, in --open or in --allow-arg)")
    s.add_argument("--open", action="append", default=[], metavar="TYPE[:KEY=VALUE,...]",
                   help="open a device at startup, uncontrolled until a client claims it; KEY=VALUE pairs go to its open() "
                        "(e.g. file:path=cap.sigmf,loop=true or tcpiq:host=10.0.0.5,port=1234); opened by the operator, so not limited as a client's arguments are (repeatable)")
    s.add_argument("--allow-arg", action="append", default=[], metavar="TYPE:KEY[,KEY...]",
                   help="let clients pass these arguments to a driver's constructor and open() (repeatable). By default they may pass what pysdrlib's drivers "
                        "allow (a serial, an index, a UHD radio's addr, a simulated radio's signal), nothing that names a host or a file, and nothing "
                        "to a driver from elsewhere: e.g. tcpiq:host,port,sample_format")
    s.add_argument("--allow-tx", action="store_true", help="let clients transmit (default: every radio only receives)")
    s.add_argument("--max-devices", type=int, default=settings.server.MAX_DEVICES, help="devices the server hosts at once (default %(default)s)")
    s.add_argument("--frontends", metavar="FILE", help="JSON (or TOML) file saying what sits between each radio and the air (LNB or converter LO, tx chain, antenna), so clients ask for over-the-air frequencies; see pysdrlib.remote.frontends")
    s.add_argument("--wire", "--rx-wire", dest="wire", default="native", help="default RX wire format: native (device's own sample layout, default), cf32, ci8, ci16, ...")
    s.add_argument("--lease", type=units.parse_time, default=settings.server.LEASE, help="seconds a silent controller keeps control, 0 = forever (default %(default)s)")
    s.add_argument("--no-shm", dest="shm", action="store_false", help="don't offer clients on this machine the samples in shared memory")
    s.add_argument("--advertise", action="store_true", help="announce this server on the local network (mDNS) so `pysdrlib discover` finds it; needs a --bind others can reach")
    s.add_argument("--advertise-name", metavar="NAME", help="the name to announce (default: this machine's host name)")
    s.add_argument("--scan-interval", type=units.parse_time, default=10.0, help="seconds between looks at which radios are attached, logging ones that appear or vanish, 0 = only at startup (default %(default)s)")
    s.add_argument("--uhd-log", metavar="LEVEL", help="how much of UHD's own console log to show: trace, debug, info, warning, error, fatal or off "
                   "(default: error, or UHD_LOG_CONSOLE_LEVEL if set)")
    s.add_argument("--log-timestamps", action="store_true", help="prefix log lines with a time (default off: journald adds one)")
    s.add_argument("--log-file", metavar="FILE", help="log to this file, with times, instead of stderr; past 10 MB it "
                   "moves to FILE.1")
    s.add_argument("--stats-interval", type=units.parse_time, default=60.0, metavar="S",
                   help="seconds between log lines per streaming device: rate published, subscribers, drops; 0 = none (default %(default)s)")
    s.add_argument("-v", "--verbose", action="store_true", help="also log debug detail")
    s.add_argument("--config", metavar="FILE", help="read options from a TOML file (keys: the options without dashes); "
                   "options given here win (see pysdrlib.remote.service)")
    s.add_argument("--install-service", action="store_true", help="install a service that runs this server with these "
                   "options and starts at boot (a systemd unit, through sudo; on Windows a scheduled task, from an "
                   "administrator terminal), and say how to start it")
    s.add_argument("--memory-max", metavar="SIZE", help="with --install-service: the most memory the service may use, as "
                   "systemd's MemoryMax= takes it (4G, infinity...; default: half this machine's memory)")
    s.add_argument("--user", action="store_true", help="with --install-service: a service that starts when you log in "
                   "(systemctl --user; a task at logon)")

    y = sub.add_parser("relay", help="host a device of another server here, so programs on this machine share one connection to it")
    y.add_argument("address", help="the far server: host, host:port or tcp://host:port")
    y.add_argument("device", nargs="?", help="id of a device it hosts, e.g. hackrf-0 (or use --open)")
    y.add_argument("--open", metavar="TYPE", help="open a new device of this type on the far server instead (the relay controls it)")
    y.add_argument("--control", choices=("auto", "yes", "no"), default="auto",
                   help="take control of the far device: if it is free (auto, default), insist (yes), or only watch it (no)")
    y.add_argument("--name", help="the id the device has here (default: the far device's)")
    y.add_argument("--bind", default="tcp://127.0.0.1:5556", help="where local programs connect (default %(default)s)")
    y.add_argument("--timeout", type=units.parse_time, default=5.0, help="seconds the far server may take to answer")
    y.add_argument("--stats-interval", type=units.parse_time, default=60.0, metavar="S", help="seconds between stats log lines; 0 = none (default %(default)s)")
    y.add_argument("--lease", type=units.parse_time, default=settings.server.LEASE, help="seconds a silent local controller keeps control, 0 = forever (default %(default)s)")
    y.add_argument("--allow-tx", action="store_true", help="let local programs transmit through the relay (the far server must allow it too)")
    y.add_argument("--no-shm", dest="shm", action="store_false", help="don't offer programs on this machine the samples in shared memory")
    y.add_argument("-v", "--verbose", action="store_true")
    y.add_argument("--advertise", action="store_true", help="announce this relay on the local network (mDNS) so `pysdrlib discover` finds it; needs a --bind others can reach")
    y.add_argument("--advertise-name", metavar="NAME", help="the name to announce (default: this machine's host name)")

    d = sub.add_parser("discover", help="list the pysdrlib servers announcing themselves on the local network")
    d.add_argument("--timeout", type=units.parse_time, default=2.0, help="seconds to listen (default %(default)s)")
    d.add_argument("--list", action="store_true", help="also ask each server what it has (as `client ADDRESS list`)")
    d.add_argument("--all-versions", action="store_true", help="also show servers speaking another protocol version")

    f = sub.add_parser("frontends", help="check a server's frontends file",
                       description="Check a frontends file (`pysdrlib server --frontends`). Opens no radio.")
    check = f.add_subparsers(dest="action", required=True).add_parser(
        "check", help="read the file, and show which attached radios its entries match")
    check.add_argument("file", metavar="FILE")

    c = sub.add_parser("client", help="talk to a pysdrlib server")
    c.add_argument("address", help="the server: host, host:port or tcp://host:port (left out: the one server in "
                   "PYSDRLIB_SERVERS, else this machine's)")
    c.add_argument("--timeout", type=units.parse_time, default=5.0)
    cmd = c.add_subparsers(dest="cmd", required=True)

    cmd.add_parser("list", help="hosted devices, attached radios and drivers")

    m = cmd.add_parser("stats", help="what each hosted device has published, to whom, and what was lost")
    m.add_argument("device", nargs="?", help="just this hosted device")
    m.add_argument("--json", action="store_true", help="all of it, as JSON")

    i = cmd.add_parser("info", help="capabilities of a hosted device")
    i.add_argument("device")

    r = cmd.add_parser("rx", help="open a new device, configure it and record")
    r.add_argument("type", nargs="?", help="device type, e.g. hackrf (optional with --serial, --label or --need: any radio that fits)")
    _choose_args(r)
    file_record.add_rx_args(r)
    r.add_argument("--rx-wire", "--wire", dest="rx_wire", help="RX wire format for this device (default: the server's)")

    w = cmd.add_parser("watch", help="record from an already hosted device without controlling it")
    w.add_argument("device")
    file_record.add_output_args(w)

    st = cmd.add_parser("set", help="change settings on a hosted device (takes control briefly)")
    st.add_argument("device")
    st.add_argument("settings", nargs="+", metavar="KEY=VALUE", help="calls set_<key>(value): rx_freq, tx_freq, rx_sample_rate, rx_gain, rx_lna_gain, ...")

    t = cmd.add_parser("tx", help="open a new device, configure it and transmit a file")
    t.add_argument("type", nargs="?", help="device type, e.g. hackrf (optional with --serial, --label or --need)")
    _choose_args(t)
    t.add_argument("-i", "--input", required=True, help="file of raw complex64 to transmit")
    t.add_argument("--tx-wire", default="native", help="TX wire format: native (device's own sample layout, default), cf32, ci8, ci16, ...")
    t.add_argument("--freq", type=units.parse_hz, help="Hz, e.g. 915M")
    t.add_argument("--rate", type=units.parse_hz, help="samples/s, e.g. 2M")
    t.add_argument("--tx-gain", type=_tx_gain, help="total TX gain: a fraction of the range (0 to 1) or decibels (30dB) "
                   "(default: the device's)")
    file_record.add_status_arg(t)
    t.add_argument("--loop", action="store_true", help="repeat the file until Ctrl+C")
    t.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="device specific setter, e.g. tx_if_gain=0 (repeatable)")
    t.add_argument("--init", action="append", default=[], metavar="KEY=VALUE", help="device constructor argument (repeatable)")
    t.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE", help="argument to the device's open() (repeatable)")

def _tx_gain(text):
    """As `--gain` takes it, without "auto" or "auto-clip" """
    gain = units.parse_gain(text)
    if gain in ("auto", "auto-clip"):
        raise units.UnitError("there is no auto gain to transmit: a fraction (0 to 1) or decibels such as 30dB")
    return gain

def build_parser():
    """A parser of just the remote commands, for `main` here (its arguments through `prepare`)"""
    p = argparse.ArgumentParser(prog="pysdrlib", description="pysdrlib remote server, relay and client")
    add_parsers(p.add_subparsers(dest="command", required=True))
    return p

def _choose_args(p):
    p.add_argument("--program", default="pysdrlib client", help="the program name the server shows for who has the radio (default %(default)r)")
    p.add_argument("--serial", help="open the unit with this serial number")
    p.add_argument("--label", help="open a unit whose label contains this (see `list`)")
    p.add_argument("--need", action="append", default=[], metavar="KEY=VALUE",
                   help="a radio must meet this or it is not used: freq (Hz, or LOW:HIGH to tune across), rate, bandwidth, channels, tx=true (repeatable; --freq/--rate are what you want)")

def _choice(args, **want):
    """RemoteDevice arguments from --program/--serial/--label/--need; --freq and --rate are what the program wants"""
    need = dict(_need(n) for n in args.need)
    want = {k: v for k, v in want.items() if v is not None}
    if args.type is not None and not (args.serial or args.label or need):
        want = {}       # a plain `rx <type>` opens a new device of it as always: --freq and --rate are only wanted when choosing
    if args.type is None and not (args.serial or args.label or need or want):
        raise SystemExit("give a device type, or --serial, --label, --need, --freq or --rate to choose a radio")
    return dict(program=args.program, serial=args.serial, label=args.label, need=need or None, want=want or None)

def _open_spec(spec):
    """`TYPE[:KEY=VALUE,...]` -> (type, {key: value})"""
    dtype, _, rest = spec.partition(":")
    return dtype.strip(), dict(parse_setting(item) for item in rest.split(",") if item.strip())

def _need(item):
    """`--need KEY=VALUE`: freq may be a span `LOW:HIGH` (Hz); tx is true or false (checked by `choose.normalize`)"""
    key, value = parse_setting(item)
    if isinstance(value, str) and ":" in value:
        low, _, high = value.partition(":")
        value = [parse_value(low), parse_value(high)]
    return key, value

def _transmit(dev, args):
    import numpy as np
    total = 0
    rate = dev.get_tx_sample_rate()

    def line():
        sent = f"{short(total, 'S')} sent" + (f" ({total / rate:.1f} s)" if rate else "")
        if args.loop:
            return f"{sent}, pass {total // in_file + 1}"
        return f"{sent}  {min(total / in_file, 1.0):4.0%}"

    try:
        with open(args.input, "rb") as f:
            if not f.seek(0, 2):
                raise SystemExit(f"{args.input} is empty")
            in_file = max(1, f.tell() // np.dtype(np.complex64).itemsize)
            f.seek(0)
            dev.start_tx()
            try:
                with Status(line, args.status) as status:
                    while True:
                        samples = np.fromfile(f, dtype=np.complex64, count=root_settings.recording.CHUNK_SAMPLES)
                        if not samples.size:
                            if not args.loop:
                                break
                            f.seek(0)
                            continue
                        total += dev.write(samples)
                        status.update()
                dev.stop_tx(drain=True)   # (write() returns once queued: all of the file goes out)
            finally:
                if dev.state["tx"]:   # (an error or Ctrl-C: at once)
                    dev.stop_tx()
    except KeyboardInterrupt:
        pass
    except FileNotFoundError:
        raise SystemExit(f"no such file: {args.input}")
    print(f"transmitted {total:,} samples from {args.input}")

def run_server(args):
    """`pysdrlib server`: host devices until Ctrl+C or SIGTERM. Logs to stderr (the journal, under systemd) or --log-file.
    --install-service installs the service instead (`service.install`, given `args.argv`: the options as typed)"""
    import logging
    import os
    from .. import logger
    if args.install_service:
        from . import service
        raise SystemExit(service.install(args.argv))
    if args.user or args.memory_max:
        raise SystemExit("error: --user and --memory-max go with --install-service")
    if args.uhd_log:   # UHD reads this when its library loads (the first scan), so set it before then
        os.environ["UHD_LOG_CONSOLE_LEVEL"] = args.uhd_log
    level = logging.DEBUG if args.verbose else logging.INFO
    try:
        logger.configure(level, timestamps=args.log_timestamps or bool(args.log_file), path=args.log_file,
                         max_bytes=settings.cli.LOG_BYTES)
    except OSError as e:
        raise SystemExit(f"error: --log-file {args.log_file}: {e.strerror}")
    log = logger.new("remote.cli")
    try:
        _serve(args, log)
    except SystemExit as e:   # (what stderr would have said belongs in the log: a task has no one else to tell)
        if args.log_file and isinstance(e.code, str):
            log.error("%s", e.code)
        raise
    except Exception:
        if args.log_file:
            log.exception("the server failed")
        raise
    finally:
        logger.unconfigure()

def _serve(args, log):
    import signal
    from .server import Server
    from .. import err
    from .discovery import NotAdvertisable
    devices = args.devices.split(",") if args.devices else None
    allowed = {}
    for spec in args.allow_arg:
        dtype, _, keys = spec.partition(":")
        if not dtype.strip() or not keys.strip():
            raise SystemExit(f"--allow-arg: expected TYPE:KEY[,KEY...], got {spec!r}")
        allowed.setdefault(dtype.strip(), []).extend(k.strip() for k in keys.split(",") if k.strip())
    bind, ports = server_endpoints(args)
    def make(advertise):
        return Server(bind, port_range=ports, devices=devices, lease=args.lease, wire=args.wire, shm=args.shm,
                      scan_interval=args.scan_interval, frontends=args.frontends, advertise=advertise,
                      name=args.advertise_name, stats_interval=args.stats_interval, max_devices=args.max_devices,
                      client_args=allowed, allow_tx=args.allow_tx)
    try:
        try:
            server = make(args.advertise or args.lan)
        except (NotAdvertisable, err.NotSupported) as e:   # (NotSupported: no zeroconf)
            if args.advertise:
                raise SystemExit(f"--advertise: {e}")
            log.warning("not announcing this server on the network (%s): clients give its address", e)   # (--lan alone)
            server = make(False)
    except ValueError as e:     # a frontends file that cannot be read or is wrong
        raise SystemExit(f"--frontends: {e}")
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))   # systemd stop: shut down cleanly
    log.info("pysdrlib server on %s, device ports %s (drivers: %s; lease %gs; shm %s)", server.endpoint,
             f"{ports[0]}-{ports[1]}" if ports else "any", devices_mod.describe_drivers(server.types()), args.lease,
             "on" if args.shm else "off")
    try:
        server.scan()
    except Exception:
        log.exception("looking for radios failed")
    try:
        for spec in args.open:
            dtype, kwargs = _open_spec(spec)
            server.open_device(dtype, kwargs=kwargs)
    except Exception as e:
        server.stop()
        raise SystemExit(f"failed to open device: {e}")
    for where in server.unmatched_frontends():
        log.warning("%s matches no radio attached or opened", where)
    try:
        server.serve_forever()
    finally:
        log.info("server stopped")

def run_relay(args):
    """`pysdrlib relay`: host a far device here until Ctrl+C, or until the far server stops answering"""
    import logging
    from .. import logger
    if args.verbose:
        logger.configure(logging.DEBUG)
    try:
        _relay(args)
    finally:
        if args.verbose:
            logger.unconfigure()

def _relay(args):
    from .server import Server
    if (args.device is None) == (args.open is None):
        raise SystemExit("error: give the id of a device on the far server, or --open TYPE")
    try:
        server = Server(args.bind, lease=args.lease, shm=args.shm, advertise=args.advertise, name=args.advertise_name, kind="relay",
                        stats_interval=args.stats_interval, allow_tx=args.allow_tx)
    except ValueError as e:
        raise SystemExit(f"error: {e}")
    try:
        worker = server.relay(args.address, args.device, open=args.open, name=args.name, timeout=args.timeout,
                              control={"auto": "auto", "yes": True, "no": False}[args.control])
    except BaseException:
        server.stop()
        raise
    mode = "controlling" if worker.upstream.token else "watching"
    print(f"relaying {worker.upstream.id} of {args.address} ({mode}) as {worker.id} on {server.endpoint}; Ctrl+C to stop")
    try:
        server.start()
        while not worker.lost.wait(0.5):
            pass
        raise SystemExit(f"error: the server at {args.address} stopped answering")
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()

def format_chain(chain):
    """A chain as one line for `list`: its direction, port, the LO it has and the antenna on it"""
    port = chain.get("port_name") or chain.get("port")
    where = f"{chain['direction']}" + (f" {port}" if port else "") + \
        (f" (channel {chain['channel']})" if chain.get("channel") is not None else "")
    lo = f", LO {chain['lo'] / 1e6:g} MHz{' (inverted)' if chain.get('invert') else ''}" if chain.get("lo") else ""
    pol = f", {chain['polarization']}" if chain.get("polarization") else ""
    return f"antenna {where}: {format_antenna(chain.get('antenna'))}{lo}{pol}"

def _radio_name(label, serial, description=""):
    """What a radio is called in `list`: its description (the frontends file's), else its label without the serial
    that has a column of its own"""
    if description:
        return description
    if serial and label.endswith(f" {serial}"):
        return label[:-len(serial) - 1]
    return label

def _megas(value, unit):
    return f"{value / 1e6:,.6g} M{unit}" if value else None

def list_rows(res) -> tuple:
    """`list`'s table: (header, rows, details) from the server's LIST reply. One row a radio: those it has open first
    (with who has it and where it is tuned), then the rest attached, then those on its USB bus that didn't answer"""
    rows, details = [], []
    by_worker = {a["hosted"]: a for a in res.get("available", []) if a["hosted"]}
    for d in res["devices"]:
        unit = by_worker.get(d["id"], {})
        serial = d.get("serial") or unit.get("serial")
        name = _radio_name(unit.get("label") or d.get("name") or d["type"], serial, d.get("description") or unit.get("description", ""))
        who = protocol.describe_client(d.get("program"), d.get("client"), "a client") if d["controlled"] else None
        at = d.get("tx") or d   # (a radio that only transmits: its transmit tuning, and no receive wire format)
        parts = (_megas(at.get("freq"), "Hz"), _megas(at.get("rate"), "S/s"), None if "tx" in d else d.get("wire"))
        tuned = ("tx " if "tx" in d else "") + ", ".join(x for x in parts if x)
        flags = [k for k, v in d.get("state", {}).items() if v and k != "open"]
        state = f"{'used by ' + who if who else 'open, free'}: {tuned}" + (f" ({', '.join(flags)})" if flags else "")
        rows.append((d["id"], d["type"], serial or "-", name, state))
        lines = [f"{key}: {d[key]}" for key in ("need", "want") if d.get(key)]
        lines += [format_chain(chain) for chain in d.get("chains", [])]
        details.append(lines)
    for a in protocol.free_units(res):
        rows.append(("-", a["driver"], a["serial"] or "-", _radio_name(a["label"], a["serial"], a.get("description", "")), "free"))
        details.append([])
    for u in res.get("unanswered", []):
        rows.append(("-", u["driver"], u["serial"] or "-", u.get("description") or u["what"], f"on USB {u['path']}, {u['reason']}"))
        details.append([])
    return ("ID", "DRIVER", "SERIAL", "RADIO", "STATE"), rows, details

def print_list(c):
    """Print the radios on the server `c` (a `Client`), as `client ADDRESS list` does"""
    res = c.listing()
    header, rows, details = list_rows(res)
    if not rows:   # (a server of simulated radios, or one whose radios are unplugged: say what it would open)
        types = protocol.openable(res)
        print("no radios on this server" + (f"; it opens {devices_mod.describe_drivers(types)}" if types else ""))
        return
    widths = [max(len(r[i]) for r in (header, *rows)) for i in range(4)]
    line = lambda r: "  ".join(f"{v:<{w}}" for v, w in zip(r[:4], widths)) + f"  {r[4]}"
    print(line(header))
    indent = " " * (widths[0] + 2)
    for row, more in zip(rows, details):
        print(line(row))
        for extra in more:
            print(f"{indent}{extra}")

def run_discover(args):
    """`pysdrlib discover`: the servers announcing themselves here, and with --list what each has"""
    from .discovery import discover
    from .control import Client
    from . import protocol
    found = discover(args.timeout, all_versions=args.all_versions)
    if not found:
        print("no servers found (a server must run with --advertise, on this network)")
    for i, s in enumerate(found):
        if args.list and i:
            print()
        other = f" protocol {s['proto']}" if s["proto"] != protocol.VERSION else ""
        print(f"{s['address']:<24} {s['name']} ({s['kind']}, pysdrlib {s['version'] or '?'}{other})")
        for extra in s["addresses"][1:]:
            print(f"{'':<24} also {extra}")
        if args.list:
            try:
                with Client(s["address"], timeout=max(args.timeout, 2.0)) as c:
                    print_list(c)
            except Exception as e:
                print(f"  cannot ask it: {e}")

def print_stats(metrics):
    """`client stats`: one paragraph per hosted device"""
    print(f"server up {metrics['uptime']:.0f}s")
    if not metrics["devices"]:
        print("  no hosted devices")
    for dev_id, m in metrics["devices"].items():
        rx, dev, tx = m["rx"], m["device"] or {}, m["tx"]
        who = f"controlled by {protocol.describe_client(m['program'], m.get('client'))}" if m["controlled"] else "uncontrolled"
        print(f"  {dev_id} ({m['type']}, {who}, {'streaming' if m['streaming'] else 'idle'}, up {m['uptime']:.0f}s)")
        print(f"    rx: {rx['samples']:,} samples published, {rx['bytes'] / 1e6:,.1f} MB in {rx['blocks']:,} blocks "
              f"({rx['wire']}); subscribers: {rx['socket_subscribers']} socket, {rx['shm_subscribers']} shm")
        if dev:
            print(f"    device: {dev.get('samples', 0):,} delivered, {dev.get('dropped', 0):,} dropped, "
                  f"{dev.get('missing', 0):,} missing, {dev.get('stalls', 0)} stalls" if "error" not in dev
                  else f"    device: {dev['error']}")
        if "upstream" in m:
            print(f"    upstream: {m['upstream']['id']} of {m['upstream']['address']}, "
                  f"{m['upstream']['dropped_blocks']:,} blocks lost on the way")
        if tx["samples"] or tx["refused"] or tx["device"]:
            print(f"    tx: {tx['samples']:,} samples in {tx['blocks']:,} blocks, {tx['refused']:,} refused"
                  + (f", device {tx['device']}" if tx["device"] else ""))
        print(f"    control: {m['control']['calls']:,} calls, {m['control']['errors']:,} failed")

def run_frontends(args):
    """`pysdrlib frontends check FILE`: read the file as the server would, and say which radios attached to this machine
    each entry matches (run it where the server runs). Exits with 1 and says why when the file can't be read or is wrong.
    No radio is opened, so what only a radio can refuse (an antenna or setting it lacks) shows when the server opens it"""
    try:
        read = frontends.load(args.file)
    except (OSError, ValueError) as e:
        print(e, file=sys.stderr)
        raise SystemExit(1)
    matched = {}
    for i in devices_mod.find():
        where = read.entry_for(i.driver, i.serial, i.label)[3]
        matched.setdefault(where, []).append(f"{i.driver}@{i.serial}" if i.serial else i.driver)
    width = max([len("ENTRY"), *(len(w) for w in read.sources)])
    if read.sources:
        print(f"{'ENTRY':<{width}}  MATCHES")
    for where in read.sources:
        print(f"{where:<{width}}  {', '.join(matched.get(where, [])) or 'no radio attached here'}")
    print(f"{args.file}: {len(read.sources)} entr{'y' if len(read.sources) == 1 else 'ies'}: ok")

CLIENT_COMMANDS = ("list", "stats", "info", "rx", "watch", "set", "tx")

def prepare(argv: list) -> list:
    """`argv` as parsed: a server's --config file's options put in (`service.expand`), and the server put in where
    `pysdrlib client` is given a command and none before it (`pysdrlib client list`: `default_server`'s)"""
    argv = list(argv)
    if argv and argv[0] == "server":
        from . import service
        return service.expand(argv)
    if not argv or argv[0] != "client":
        return argv
    i = 1
    while i < len(argv) and argv[i].startswith("-"):   # (its own options: --timeout S)
        i += 1 if argv[i] in ("-h", "--help") or "=" in argv[i] else 2
    if i < len(argv) and argv[i] in CLIENT_COMMANDS:
        argv.insert(i, default_server())
    return argv

def default_server() -> str:
    """The server `pysdrlib client` talks to when given none: the one in PYSDRLIB_SERVERS, else this machine's"""
    from .. import targets
    listed = targets.servers()
    if len(listed) > 1:
        raise SystemExit(f"error: PYSDRLIB_SERVERS lists {len(listed)} servers: name one ({', '.join(map(targets.short, listed))})")
    return listed[0] if listed else targets.endpoint("localhost")

def run_client(args):
    """`pysdrlib client`: list, info, stats, rx, watch, set and tx"""
    from .client import RemoteDevice
    from .control import Client
    if args.cmd == "list":
        with Client(args.address, args.timeout) as c:
            print_list(c)
    elif args.cmd == "stats":
        with Client(args.address, args.timeout) as c:
            metrics = c.metrics(args.device)
        if args.json:
            print(json.dumps(metrics, indent=2))
        else:
            print_stats(metrics)
    elif args.cmd == "info":
        with RemoteDevice(args.address, id=args.device, timeout=args.timeout) as dev:
            print(json.dumps(dev.capabilities, indent=2))
    elif args.cmd == "rx":
        file_record.check(args)
        dev = RemoteDevice(args.address, args.type, timeout=args.timeout, wire=args.rx_wire,
                           init_kwargs=dict(parse_setting(i) for i in args.init),
                           **_choice(args, freq=args.freq, rate=args.rate))
        dev.open(**dict(parse_setting(a) for a in args.arg))
        with dev:
            file_record.configure_and_record(dev, args)
    elif args.cmd == "watch":
        file_record.check_output(args)
        with RemoteDevice(args.address, id=args.device, timeout=args.timeout) as dev:
            file_record.record_and_report(dev, args)
    elif args.cmd == "set":
        with RemoteDevice(args.address, id=args.device, timeout=args.timeout) as dev:
            dev.claim()
            try:
                apply_settings(dev, [parse_setting(s) for s in args.settings])
            finally:
                dev.release()
    elif args.cmd == "tx":
        dev = RemoteDevice(args.address, args.type, timeout=args.timeout, tx_wire=args.tx_wire,
                           init_kwargs=dict(parse_setting(i) for i in args.init),
                           **_choice(args, freq=args.freq, rate=args.rate))
        dev.open(**dict(parse_setting(a) for a in args.arg))
        with dev:
            dev.initialize(freq=args.freq, rate=args.rate, tx_gain=args.tx_gain)
            apply_settings(dev, [parse_setting(x) for x in args.set])
            print(f"{dev.id}: freq={dev.get_rx_freq():,.0f} rate={dev.get_rx_sample_rate():,.0f} tx_wire={dev.tx_wire_name}")
            _transmit(dev, args)

def run(args):
    """Run the command `args` names (`server`, `relay` or `client`); errors exit with a message instead of a traceback"""
    try:
        import zmq  # noqa: F401
    except ImportError:
        raise SystemExit("pysdrlib's remote support needs pyzmq: pip install pysdrlib[remote]")
    import zmq
    try:
        {"server": run_server, "relay": run_relay, "client": run_client, "discover": run_discover, "frontends": run_frontends}[args.command](args)
    except (TimeoutError, OSError, zmq.ZMQError) as e:
        raise SystemExit(f"error: {e}")
    except Exception as e:
        from .. import err
        if isinstance(e, (err.Error, ValueError)):
            raise SystemExit(f"error: {e}")
        raise

def main(argv=None):
    """The remote commands on their own (`pysdrlib.cli.main` is the whole `pysdrlib` command)"""
    argv = sys.argv[1:] if argv is None else list(argv)
    args = build_parser().parse_args(prepare(argv))
    args.argv = argv[1:]   # (as typed: what `server --install-service` puts in the unit)
    run(args)

if __name__ == "__main__":
    sys.exit(main())
