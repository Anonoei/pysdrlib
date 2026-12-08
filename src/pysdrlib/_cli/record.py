"""`pysdrlib record`: record from a radio to a file

    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record <driver> --freq 433.92e6 --rate 2e6 --rx-gain auto --headroom 6 -f ci8 -o capture.sigmf -t 10
    pysdrlib record --serial <serial> -o out.cfile -n 1000000
    pysdrlib record radiohost/<driver>-0 -o out.cfile -t 5                # a server's radio, as it is set
    pysdrlib record radiohost/<driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record tcpiq://host:1234 --rate 2e6 -o out.cfile -t 5
    pysdrlib record <driver> --set rx_lna_gain=16 -o out.cfile -t 5
    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile         # until Ctrl-C
    pysdrlib record <driver> --freq 2.4e9 -c 0,1 -o out.sigmf -t 5        # two channels: out-ch0, out-ch1

Recordings are raw complex64 (GNU Radio `.cfile`) by default; `-f` picks another format (ci16, ci8, cu8...), and an
output ending in `.sigmf` (or `--sigmf`) records SigMF, with the rate, frequency, retunes and lost samples in its
metadata. Numbers take units (`pysdrlib.units`): `--freq 433.92M --rate 250k -n 1M -t 5min --size 2GB`. A recording runs until Ctrl-C (or SIGTERM), or to the
first of `-n`, `-t` and `--size` (the sample file's size) when given. `--rx-gain` is a fraction of the gain range, decibels (`30dB`), or `auto`: `Device.find_gain` measures the signal there is before
recording starts and sets the highest gain that doesn't clip, less `--headroom` dB. A burst that misses the measurement
isn't seen, so leave headroom for one. `auto-snr` sets the least gain below that with the best SNR
(`find_gain(goal="snr")`): past the point where the front end's noise takes over, more gain only adds distortion.

`-c 0,1` records several channels together, a file each. `--freq` and `--rx-gain` apply to each (`auto` is found for
each); `--set` calls its setter without a channel, so it changes channel 0.

`pysdrlib client ADDRESS rx` (see `pysdrlib.remote.cli`) takes the same options for a radio of a server.
"""
import argparse
import contextlib
import signal
import sys
import threading

import numpy as np

from .. import options, units
from ..options import parse_setting
from ..recording import gain_timeout, record
from ..status import Status, short

def apply_settings(dev, settings):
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

def _channels(text):
    """"0" or "0,1" -> a tuple of channel numbers"""
    try:
        out = tuple(int(c) for c in text.split(","))
    except ValueError:
        out = ()
    if not out or min(out) < 0 or len(set(out)) != len(out):
        raise argparse.ArgumentTypeError(f"expected a channel or several, such as 0 or 0,1, not {text!r}")
    return out

def add_output_args(p):
    """What to write, and when to stop"""
    p.add_argument("-o", "--output", required=True,
                   help="file to record to; a name ending in .sigmf records SigMF (NAME.sigmf-data and NAME.sigmf-meta)")
    p.add_argument("-f", "--format",
                   help="sample format of the file (default: what its extension names, e.g. .cs16, else cf32: two float32, a "
                        "GNU Radio .cfile): see pysdrlib.Formats, e.g. ci16, ci8, cu8; integer formats saturate at full scale")
    p.add_argument("--sigmf", action="store_true", help="record SigMF whatever the output's name")
    p.add_argument("--description", help="what the recording is (SigMF only)")
    p.add_argument("-c", "--channel", type=_channels, default=(0,), metavar="N[,N...]",
                   help="receive channel, or several, each into its own file: out.sigmf becomes out-ch0.sigmf, out-ch1.sigmf "
                        "(default 0)")
    add_status_arg(p)
    p.add_argument("-n", "--samples", type=units.parse_count, help="stop after this many samples")
    p.add_argument("-t", "--time", type=units.parse_time, help="stop after this long: seconds, or 500ms, 5m, 2h")
    p.add_argument("--size", type=units.parse_size, help="stop before the sample file would pass this size, e.g. 500MB or 2GiB")

def add_rx_args(p, settings=True):
    """The options of a command that configures a radio and records it (`record`, `client rx`). settings: `--init` and
    `--arg` too (`options.add_device_args` adds them otherwise)"""
    add_output_args(p)
    if settings:
        options.add_settings_args(p)
    p.add_argument("--freq", type=units.parse_hz, help="Hz, e.g. 433.92M")
    p.add_argument("--rate", type=units.parse_hz, help="samples/s, e.g. 2.4M")
    p.add_argument("--rx-gain", type=units.parse_gain,
                   help="fraction of the gain range (0 to 1), decibels (30dB), `auto`: the highest gain at which the signal "
                        "there is now doesn't clip, or `auto-snr`: the least gain below that with the best SNR")
    p.add_argument("--headroom", type=units.parse_db, metavar="DB", help="with --rx-gain auto: set this many dB below the gain found "
                        "(auto-snr: below the most that doesn't clip)")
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
    """What is wrong with what to write (`add_output_args`)"""
    from ..base import Formats
    from ..file.sigmf import is_sigmf
    fmt = _format(args)
    if args.size is not None and args.size < fmt.bytes:
        raise SystemExit(f"error: --size {args.size} bytes holds no {fmt.name} sample ({fmt.bytes} bytes)")
    if (args.sigmf or is_sigmf(args.output)) and fmt.sigmf is None:
        raise SystemExit(f"error: SigMF has no datatype for {fmt.name}")
    if getattr(args, "description", None) is not None and not (args.sigmf or is_sigmf(args.output)):
        raise SystemExit("error: --description is SigMF metadata: name the output .sigmf, or give --sigmf")
    if not (args.sigmf or is_sigmf(args.output)) and args.format is None and Formats.from_extension(args.output) is None:
        print(f"note: {args.output} names no format: raw {fmt.name} with no metadata (an output ending in .sigmf records "
              f"SigMF; -f picks the format)", file=sys.stderr)

def check(args):
    """What is wrong with the options, found before a radio is opened"""
    check_output(args)
    gain = args.rx_gain
    if args.headroom is not None:
        if gain not in ("auto", "auto-snr"):
            raise SystemExit("error: --headroom goes with --rx-gain auto or auto-snr")
        if args.headroom < 0:
            raise SystemExit("error: --headroom is 0 dB or more")
    if gain in ("auto", "auto-snr"):
        for key, _ in (parse_setting(s) for s in args.set):
            name = key.removeprefix("set_")
            if name.startswith("rx_") and "gain" in name:
                raise SystemExit(f"error: --rx-gain {gain} would overwrite --set {key}: give one or the other")

def _configure_hosted(dev, args, gain):
    """A radio a server already had open: change only what the options give (`initialize` would put the gain back to
    its default), controlling it only for that, or to start it"""
    if dev.state["rx"] and not set(args.channel) <= set(dev.rx_channels):
        raise SystemExit(f"error: {dev.id} is receiving channel(s) {','.join(map(str, dev.rx_channels))}, not "
                         f"{','.join(map(str, args.channel))}")
    changes = args.freq is not None or args.rate is not None or args.rx_gain is not None or args.set
    if changes or not dev.state["rx"]:
        dev.claim()
    for ch in args.channel:
        if args.freq is not None:
            dev.set_rx_freq(args.freq, channel=ch)
        if args.rate is not None:
            dev.set_rx_sample_rate(args.rate, channel=ch)
        if gain is not None:
            dev.set_rx_gain(gain, channel=ch)

def _configure(dev, args, gain):
    """A radio opened for this: `initialize`, which sets up channel 0, and the other channels asked for the same way"""
    dev.initialize(freq=args.freq, rate=args.rate, rx_gain=gain)
    for ch in args.channel:
        if ch:
            dev.set_rx_freq(dev.get_rx_freq() if args.freq is None else args.freq, channel=ch)
            if dev.caps.shared.get("rate") != "device":
                dev.set_rx_sample_rate(dev.get_rx_sample_rate(), channel=ch)
            dev.set_rx_gain(gain, channel=ch)

def configure_and_record(dev, args):
    """Configure the opened radio as the options say, then record it"""
    missing = [ch for ch in args.channel if ch >= dev.caps.channels.get("rx", 1)]
    if missing:
        raise SystemExit(f"error: {dev.NAME} has {dev.caps.channels.get('rx', 1)} receive channel(s): "
                         f"no channel {missing[0]}")
    auto = args.rx_gain in ("auto", "auto-snr")
    gain = None if auto else args.rx_gain
    if dev.attached:   # (a server's, attached to by its id)
        _configure_hosted(dev, args, gain)
    else:
        _configure(dev, args, gain)
    apply_settings(dev, [parse_setting(s) for s in args.set])
    for ch in args.channel:
        which = f" channel {ch}:" if args.channel != (0,) else ":"
        print(f"{dev.id or dev.NAME}{which} freq={dev.get_rx_freq(ch):,.0f} "
              f"rate={dev.get_rx_sample_rate(ch):,.0f}" + (f" wire={dev.wire}" if dev.wire else ""))
    if auto:
        print("auto gain: measuring ...", flush=True)
        chans = args.channel if len(args.channel) > 1 else args.channel[0]
        found = dev.find_gain(channel=chans, headroom_db=args.headroom or 0.0,
                              timeout=gain_timeout(dev, args.channel[0], args.timeout),
                              goal="snr" if args.rx_gain == "auto-snr" else "clip")
        for ch in args.channel:
            fraction = found[ch] if len(args.channel) > 1 else found
            which = f" channel {ch}" if args.channel != (0,) else ""
            print(f"auto gain{which}: {fraction:.2f} of the range ({dev.get_rx_gain_db(channel=ch):g} dB)")
    record_and_report(dev, args)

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

def plan(args, fmt, rate) -> str:
    """The line saying what a recording will write, and when it stops"""
    stops = [f for f in ((f"{args.samples:,} samples" if args.samples else None),
                         (f"{args.time:g} s" if args.time else None),
                         (f"{short(args.size, 'B')}" if args.size else None)) if f]
    each = f" ({len(args.channel)} channels)" if len(args.channel) > 1 else ""
    return (f"recording {fmt.name}, {short(rate * fmt.bytes * len(args.channel), 'B')}/s{each}, "
            + (f"until {' or '.join(stops)} (or Ctrl-C)" if stops else "until Ctrl-C"))

def record_and_report(dev, args):
    """`pysdrlib.record` as the options say, showing its progress; Ctrl-C (or SIGTERM) ends it"""
    fmt = _format(args)
    last = []
    print(plan(args, fmt, dev.get_rx_sample_rate(args.channel[0])), flush=True)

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
            record(dev, args.output, fmt.name,
                   channel=args.channel if len(args.channel) > 1 else args.channel[0], samples=args.samples, seconds=args.time, size=args.size,
                   timeout=args.timeout, sigmf=bool(args.sigmf) or None,
                   description=getattr(args, "description", None), progress=progress)
        except KeyboardInterrupt as exc:   # (it may have come before `progress` heard of what was written)
            done = getattr(exc, "recording", None)
            if done is not None and done.samples:
                last[:] = [done]
    if not last:
        print("stopped before any samples")
        return
    r = last[0]
    dropped = dev.dropped_blocks   # (blocks a server's stream lost on the way)
    lost = f" ({dropped} blocks dropped)" if dropped else ""
    clipped = f", {r.clipped:,} clipped" if r.clipped else ""
    wrote = ", ".join(str(part.path) for part in r.channels) or r.path
    each = " each" if r.channels else ""
    print(f"wrote {r.samples:,} samples{each} to {wrote}{' (SigMF)' if r.sigmf else ''}{clipped}{lost}")

def add_arguments(sub):
    """Add the `record` command to the `pysdrlib` command's subparsers (or another's: `options.add_record_command`).
    -> its parser"""
    p = sub.add_parser("record", help="record from a radio to a file", description=__doc__.split("\n\n")[0])
    options.add_device_args(p, dest="type")
    add_rx_args(p, settings=False)
    p.add_argument("--timeout", type=units.parse_time, default=5.0,
                   help="seconds the radio may be late with samples (default %(default)s)")
    return p

def run(args):
    """`pysdrlib record`; errors exit with a message instead of a traceback"""
    from .. import err
    try:
        check(args)
        try:
            dev = options.open_device(args, args.type)
        except TypeError as e:   # an --init or --arg the driver doesn't take
            raise SystemExit(f"error: {e}")
        try:
            configure_and_record(dev, args)
        finally:
            if dev.state["open"]:
                dev.close()   # (a server's radio that was hosted already stays there)
    except (err.Error, OSError, ValueError, ImportError) as e:
        raise SystemExit(f"error: {e}")
    return 0
