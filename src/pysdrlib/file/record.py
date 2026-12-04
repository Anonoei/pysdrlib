"""`pysdrlib record`: record from a radio attached here to a file

    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record <driver> --freq 433.92e6 --rate 2e6 --rx-gain auto --headroom 6 -f ci8 -o capture.sigmf -t 10
    pysdrlib record --serial <serial> -o out.cfile -n 1000000
    pysdrlib record <driver> --set rx_lna_gain=16 -o out.cfile -t 5

Recordings are raw complex64 (GNU Radio `.cfile`) by default; `-f` picks another format (ci16, ci8, cu8...), and an
output ending in `.sigmf` (or `--sigmf`) records SigMF, with the rate, frequency, retunes and lost samples in its
metadata. `--rx-gain` is a fraction of the gain range, or `auto`: `Device.find_gain` measures the signal there is before
recording starts and sets the highest gain that doesn't clip, less `--headroom` dB. A burst that misses the measurement
isn't seen, so leave headroom for one.

`pysdrlib client ADDRESS rx` (see `pysdrlib.remote.cli`) takes the same options for a radio of a server.
"""
import time

CHUNK_SAMPLES = 65536

def _number(text):
    """'100e6' -> 100000000.0, '16' -> 16, anything else stays a string"""
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text

def _value(text):
    """A command line value: a number, true/false, none, or the text"""
    lower = text.strip().lower()
    if lower in ("true", "false"):
        return lower == "true"
    if lower == "none":
        return None
    return _number(text)

def _setting(item):
    key, eq, value = item.partition("=")
    if not eq:
        raise SystemExit(f"expected KEY=VALUE, got {item!r}")
    key = key.strip()
    if key in ("serial", "serial_number", "addr") and value.strip().lower() != "none":
        return key, value.strip()   # text, even when it is all digits ("00000001")
    return key, _value(value)

def _apply(dev, settings):
    for key, value in settings:
        name = key if key.startswith("set_") else f"set_{key}"
        print(f"{name}({value}) -> {getattr(dev, name)(value)}")

def _record_args(p):
    """What to write, and when to stop"""
    p.add_argument("-o", "--output", required=True,
                   help="file to record to; a name ending in .sigmf records SigMF (NAME.sigmf-data and NAME.sigmf-meta)")
    p.add_argument("-f", "--format", default="cf32",
                   help="sample format of the file (default %(default)s: two float32, a GNU Radio .cfile): see pysdrlib.Formats, "
                        "e.g. ci16, ci8, cu8; integer formats saturate at full scale")
    p.add_argument("--sigmf", action="store_true", help="record SigMF whatever the output's name")
    p.add_argument("-n", "--samples", type=int, help="stop after this many samples")
    p.add_argument("-t", "--time", type=float, help="stop after this many seconds")

def add_rx_args(p):
    """The options of a command that configures a radio and records it (`record`, `client rx`)"""
    _record_args(p)
    p.add_argument("--init", action="append", default=[], metavar="KEY=VALUE", help="device constructor argument (repeatable)")
    p.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE",
                   help="argument to the device's open(), e.g. path=cap.sigmf for `file`, host=... for `tcpiq` (repeatable)")
    p.add_argument("--freq", type=_number)
    p.add_argument("--rate", type=_number)
    p.add_argument("--rx-gain", type=_number,
                   help="fraction of the gain range (0 to 1), or `auto`: the highest gain at which the signal there is now doesn't clip")
    p.add_argument("--headroom", type=float, metavar="DB", help="with --rx-gain auto: set this many dB below the gain found")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="device specific setter, e.g. rx_lna_gain=16 (repeatable)")

def _check_stop(args):
    if args.samples is None and args.time is None:
        raise SystemExit("give a stop condition: -n SAMPLES and/or -t SECONDS")

def _format(args):
    from ..base import Formats
    try:
        return Formats.get(args.format)
    except KeyError as e:
        raise SystemExit(f"error: {e.args[0]}")

def check(args):
    """What is wrong with the options, found before a radio is opened"""
    _check_stop(args)
    _format(args)
    gain = args.rx_gain
    if isinstance(gain, str) and gain != "auto":
        raise SystemExit(f"error: --rx-gain is a fraction of the gain range or `auto`, not {gain!r}")
    if args.headroom is not None:
        if gain != "auto":
            raise SystemExit("error: --headroom goes with --rx-gain auto")
        if not 0 <= args.headroom < float("inf"):
            raise SystemExit("error: --headroom is 0 dB or more")
    if gain == "auto":
        for key, _ in (_setting(s) for s in args.set):
            name = key.removeprefix("set_")
            if name.startswith("rx_") and "gain" in name:
                raise SystemExit(f"error: --rx-gain auto would overwrite --set {key}: give one or the other")

def configure_and_record(dev, args):
    """Configure the opened radio as the options say, then record it"""
    auto = args.rx_gain == "auto"
    dev.initialize(cf=args.freq, Fs=args.rate, rx_gain=None if auto else args.rx_gain)
    _apply(dev, [_setting(s) for s in args.set])
    wire = getattr(dev, "wire", None)   # (a server's radio)
    print(f"{getattr(dev, "id", None) or dev.NAME}: cf={dev.get_rx_freq():,.0f} Fs={dev.get_rx_sample_rate():,.0f}"
          + (f" wire={wire}" if wire else ""))
    if auto:
        fraction = dev.find_gain(headroom_db=args.headroom or 0.0)
        print(f"auto gain: {fraction:.2f} of the range ({dev.get_rx_gain_db():g} dB)")
    dev.start_rx()
    try:
        _record(dev, args)
    finally:
        dev.stop_rx()

def _record(dev, args):
    """Record the stream to `args.output` until -n samples or -t seconds (or Ctrl-C). The RxMeta of every block goes to
    the sink: a SigMF recording gets the rate, frequency, retunes and lost samples"""
    from .sink import FileSink
    from .sigmf import is_sigmf
    _check_stop(args)
    fmt = _format(args)
    rate = dev.get_rx_sample_rate() or 1e6
    total = 0
    start = time.monotonic()
    sigmf = bool(args.sigmf) or is_sigmf(args.output)
    context = dev.get_rx_context() if sigmf else None   # (the chain, reference and gains: only SigMF keeps them)
    sink = FileSink(args.output, fmt.name, clip=True, scale=True, sigmf=sigmf, hw=getattr(dev, "id", None),   # (else context's)
                    context=context)
    with sink:
        try:
            while args.samples is None or total < args.samples:
                if args.time is not None and time.monotonic() - start >= args.time:
                    break
                count = CHUNK_SAMPLES if args.samples is None else min(CHUNK_SAMPLES, args.samples - total)
                x, m = dev.read(count, timeout=args.timeout + count / rate, meta=True)
                sink.write(x, meta=m)
                total += len(x)
        except KeyboardInterrupt:
            pass
    dropped = getattr(dev, "dropped_blocks", 0)   # (blocks a server's stream lost on the way)
    lost = f" ({dropped} blocks dropped)" if dropped else ""
    clipped = f", {sink.clipped:,} clipped" if sink.clipped else ""
    print(f"wrote {total:,} samples to {sink.path}{' (SigMF)' if sink.sigmf else ''}{clipped}{lost}")

def add_arguments(sub):
    """Add the `record` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("record", help="record from a radio attached here", description=__doc__.split("\n\n")[0])
    p.add_argument("type", nargs="?", help="device type (optional with --serial or --label)")
    p.add_argument("--serial", help="open the unit with this serial number")
    p.add_argument("--label", help="open a unit whose label contains this")
    add_rx_args(p)
    p.add_argument("--timeout", type=float, default=5.0,
                   help="seconds the radio may be late with samples (default %(default)s)")

def _open(args):
    """The radio the options name, opened"""
    from .. import devices
    init = dict(_setting(i) for i in args.init)
    open_args = dict(_setting(a) for a in args.arg)
    name = args.type
    if args.label is not None or name is None:
        if args.label is None and args.serial is None:
            raise SystemExit("error: give a device type, or --serial or --label to choose a radio")
        found = [info for info in devices.find(name)
                 if (args.label is None or args.label.lower() in info.label.lower())
                 and (args.serial is None or (info.serial or "").lower().endswith(args.serial.lower()))]
        if not found:
            wanted = " ".join(f"--{k} {v}" for k, v in (("label", args.label), ("serial", args.serial)) if v is not None)
            raise SystemExit(f"error: no {name or 'radio'} attached matches {wanted}")
        name = found[0].driver
        open_args = {**found[0].open_args, **open_args}
    elif args.serial is not None:
        open_args["serial"] = args.serial
    dev = devices.device(name, **init)
    dev.open(**open_args)
    return dev

def run(args):
    """`pysdrlib record`; errors exit with a message instead of a traceback"""
    from .. import err
    check(args)
    try:
        dev = _open(args)
        with dev:
            configure_and_record(dev, args)
    except (err._Error, OSError) as e:
        raise SystemExit(f"error: {e}")
    return 0
