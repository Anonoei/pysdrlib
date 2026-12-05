"""`pysdrlib record`: record from a radio to a file

    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record <driver> --freq 433.92e6 --rate 2e6 --rx-gain auto --headroom 6 -f ci8 -o capture.sigmf -t 10
    pysdrlib record --serial <serial> -o out.cfile -n 1000000
    pysdrlib record radiohost/<driver>-0 -o out.cfile -t 5                # a server's radio, as it is set
    pysdrlib record radiohost/<driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record tcpiq://host:1234 --rate 2e6 -o out.cfile -t 5
    pysdrlib record <driver> --set rx_lna_gain=16 -o out.cfile -t 5
    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile         # until Ctrl-C

Recordings are raw complex64 (GNU Radio `.cfile`) by default; `-f` picks another format (ci16, ci8, cu8...), and an
output ending in `.sigmf` (or `--sigmf`) records SigMF, with the rate, frequency, retunes and lost samples in its
metadata. Numbers take units (`pysdrlib.units`): `--freq 433.92M --rate 250k -n 1M -t 5min --size 2GB`. A recording runs until Ctrl-C (or SIGTERM), or to the
first of `-n`, `-t` and `--size` (the sample file's size) when given. `--rx-gain` is a fraction of the gain range, decibels (`30dB`), or `auto`: `Device.find_gain` measures the signal there is before
recording starts and sets the highest gain that doesn't clip, less `--headroom` dB. A burst that misses the measurement
isn't seen, so leave headroom for one.

`pysdrlib client ADDRESS rx` (see `pysdrlib.remote.cli`) takes the same options for a radio of a server.
"""
import argparse
import contextlib
import signal
import threading

import numpy as np

from .. import options, units
from ..options import parse_setting
from ..recording import _gain_timeout, record
from ..status import Status, short

def _apply(dev, settings):
    for key, value in settings:
        name = key if key.startswith("set_") else f"set_{key}"
        setter = getattr(dev, name, None)
        if setter is None:
            raise SystemExit(f"error: {dev.NAME} has no setting {key!r} ({name})")
        try:
            result = setter(value)
        except (TypeError, ValueError) as e:
            raise SystemExit(f"error: {name}({value!r}): {e}")
        print(f"{name}({value}) -> {result}")

def add_status_arg(p):
    p.add_argument("--status", action=argparse.BooleanOptionalAction,
                   help="show progress on stderr (default: when it is a terminal; --status elsewhere writes a line every 5 s)")

def _record_args(p):
    """What to write, and when to stop"""
    p.add_argument("-o", "--output", required=True,
                   help="file to record to; a name ending in .sigmf records SigMF (NAME.sigmf-data and NAME.sigmf-meta)")
    p.add_argument("-f", "--format",
                   help="sample format of the file (default: what its extension names, e.g. .cs16, else cf32: two float32, a "
                        "GNU Radio .cfile): see pysdrlib.Formats, e.g. ci16, ci8, cu8; integer formats saturate at full scale")
    p.add_argument("--sigmf", action="store_true", help="record SigMF whatever the output's name")
    p.add_argument("--description", help="what the recording is (SigMF only)")
    add_status_arg(p)
    p.add_argument("-n", "--samples", type=units.parse_count, help="stop after this many samples")
    p.add_argument("-t", "--time", type=units.parse_time, help="stop after this long: seconds, or 500ms, 5m, 2h")
    p.add_argument("--size", type=units.parse_size, help="stop before the sample file would pass this size, e.g. 500MB or 2GiB")

def add_rx_args(p):
    """The options of a command that configures a radio and records it (`record`, `client rx`)"""
    _record_args(p)
    p.add_argument("--init", action="append", default=[], metavar="KEY=VALUE", help="device constructor argument (repeatable)")
    p.add_argument("--arg", action="append", default=[], metavar="KEY=VALUE",
                   help="argument to the device's open(), e.g. path=cap.sigmf for `file`, host=... for `tcpiq` (repeatable)")
    p.add_argument("--freq", type=units.parse_hz, help="Hz, e.g. 433.92M")
    p.add_argument("--rate", type=units.parse_hz, help="samples/s, e.g. 2.4M")
    p.add_argument("--rx-gain", type=units.parse_gain,
                   help="fraction of the gain range (0 to 1), decibels (30dB), or `auto`: the highest gain at which the signal "
                        "there is now doesn't clip")
    p.add_argument("--headroom", type=units.parse_db, metavar="DB", help="with --rx-gain auto: set this many dB below the gain found")
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE", help="device specific setter, e.g. rx_lna_gain=16 (repeatable)")

def _format(args):
    from ..base import Formats
    try:
        if args.format is None:
            return Formats.from_extension(args.output) or Formats.get("cf32")
        return Formats.get(args.format)
    except KeyError as e:
        raise SystemExit(f"error: {e.args[0]}")

def check_output(args):
    """What is wrong with what to write (`_record_args`)"""
    from .sigmf import is_sigmf
    fmt = _format(args)
    if args.size is not None and args.size < fmt.bytes:
        raise SystemExit(f"error: --size {args.size} bytes holds no {fmt.name} sample ({fmt.bytes} bytes)")
    if (args.sigmf or is_sigmf(args.output)) and fmt.sigmf is None:
        raise SystemExit(f"error: SigMF has no datatype for {fmt.name}")
    if getattr(args, "description", None) is not None and not (args.sigmf or is_sigmf(args.output)):
        raise SystemExit("error: --description is SigMF metadata: name the output .sigmf, or give --sigmf")

def check(args):
    """What is wrong with the options, found before a radio is opened"""
    check_output(args)
    gain = args.rx_gain
    if args.headroom is not None:
        if gain != "auto":
            raise SystemExit("error: --headroom goes with --rx-gain auto")
        if args.headroom < 0:
            raise SystemExit("error: --headroom is 0 dB or more")
    if gain == "auto":
        for key, _ in (parse_setting(s) for s in args.set):
            name = key.removeprefix("set_")
            if name.startswith("rx_") and "gain" in name:
                raise SystemExit(f"error: --rx-gain auto would overwrite --set {key}: give one or the other")

def _configure_hosted(dev, args, gain):
    """A radio a server already had open: change only what the options give (`initialize` would put the gain back to
    its default), controlling it only for that, or to start it"""
    changes = args.freq is not None or args.rate is not None or args.rx_gain is not None or args.set
    if changes or not dev.state["rx"]:
        dev.claim()
    if args.freq is not None:
        dev.set_rx_freq(args.freq)
    if args.rate is not None:
        dev.set_rx_sample_rate(args.rate)
    if isinstance(gain, tuple):
        dev.set_rx_gain_db(gain[1])
    elif gain is not None:
        dev.set_rx_gain(gain)

def configure_and_record(dev, args):
    """Configure the opened radio as the options say, then record it"""
    auto = args.rx_gain == "auto"
    gain = None if auto else args.rx_gain
    db = isinstance(gain, tuple)
    if getattr(dev, "_target", (None, None))[1] is not None:   # (a server's, attached to by its id)
        _configure_hosted(dev, args, gain)
    else:
        dev.initialize(freq=args.freq, rate=args.rate, rx_gain=None if db else gain, rx_gain_db=gain[1] if db else None)
    _apply(dev, [parse_setting(s) for s in args.set])
    wire = getattr(dev, "wire", None)   # (a server's radio)
    print(f"{getattr(dev, "id", None) or dev.NAME}: freq={dev.get_rx_freq():,.0f} rate={dev.get_rx_sample_rate():,.0f}"
          + (f" wire={wire}" if wire else ""))
    if auto:
        print("auto gain: measuring ...", flush=True)
        fraction = dev.find_gain(headroom_db=args.headroom or 0.0, timeout=_gain_timeout(dev, 0, args.timeout))
        print(f"auto gain: {fraction:.2f} of the range ({dev.get_rx_gain_db():g} dB)")
    _record(dev, args)

@contextlib.contextmanager
def _stopped_like_ctrl_c():
    """SIGTERM and SIGHUP end the recording as Ctrl-C does, so that its files are finished. (A second one ends the
    process; one that is ignored stays ignored)"""
    def stop(signum, frame):
        signal.signal(signum, signal.SIG_DFL)
        raise KeyboardInterrupt
    before = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP"):
            signum = getattr(signal, name, None)
            if signum is not None and signal.getsignal(signum) not in (signal.SIG_IGN, None):
                before[signum] = signal.signal(signum, stop)
    try:
        yield
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)

def _record(dev, args):
    """`pysdrlib.record` as the options say, showing its progress; Ctrl-C (or SIGTERM) ends it"""
    fmt = _format(args)
    last = []

    def line():
        if not last:
            return "waiting for samples"
        r = last[0]
        level = f"{20 * np.log10(r.peak):.1f} dBFS" if r.peak else "-"
        return (f"{r.elapsed:7.1f} s  {short(r.samples, 'S')}  {short(r.bytes, 'B')}"
                + (f"  {r.fraction:4.0%}" if r.fraction is not None else "")
                + f"  peak {level}" + (f"  {r.clipped:,} clipped" if r.clipped else "")
                + (f"  {r.lost:,} lost" if r.lost else ""))

    with Status(line, args.status) as status, _stopped_like_ctrl_c():
        def progress(r):
            last[:] = [r]
            status.update()
        try:
            record(dev, args.output, fmt.name, samples=args.samples, seconds=args.time, size=args.size,
                   timeout=args.timeout, sigmf=bool(args.sigmf) or None,
                   description=getattr(args, "description", None), progress=progress)
        except KeyboardInterrupt:
            pass
    if not last:
        print("stopped before any samples")
        return
    r = last[0]
    dropped = getattr(dev, "dropped_blocks", 0)   # (blocks a server's stream lost on the way)
    lost = f" ({dropped} blocks dropped)" if dropped else ""
    clipped = f", {r.clipped:,} clipped" if r.clipped else ""
    print(f"wrote {r.samples:,} samples to {r.path}{' (SigMF)' if r.sigmf else ''}{clipped}{lost}")

def add_arguments(sub):
    """Add the `record` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("record", help="record from a radio to a file", description=__doc__.split("\n\n")[0])
    options.add_device_args(p, dest="type", settings=False)   # (add_rx_args has --init and --arg)
    add_rx_args(p)
    p.add_argument("--timeout", type=units.parse_time, default=5.0,
                   help="seconds the radio may be late with samples (default %(default)s)")

def run(args):
    """`pysdrlib record`; errors exit with a message instead of a traceback"""
    from .. import err
    check(args)
    try:
        try:
            dev = options.open_device(args, args.type)
        except TypeError as e:   # an --init or --arg the driver doesn't take
            raise SystemExit(f"error: {e}")
        try:
            configure_and_record(dev, args)
        finally:
            dev._end_session()   # closes what was opened here; a server's radio that was hosted already stays
    except (err.Error, OSError, ValueError, ImportError) as e:
        raise SystemExit(f"error: {e}")
    return 0
