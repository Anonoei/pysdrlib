"""`pysdrlib record`: record from a radio to a file

    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record <driver> --freq 433.92e6 --rate 2e6 --gain auto --headroom 6 -f ci8 -o capture.sigmf -t 10
    pysdrlib record --serial <serial> -o out.cfile -n 1000000
    pysdrlib record radiohost/<driver>-0 -o out.cfile -t 5                # a server's radio, as it is set
    pysdrlib record radiohost/<driver> --freq 100e6 --rate 2e6 -o out.cfile -t 5
    pysdrlib record tcpiq://host:1234 --rate 2e6 -o out.cfile -t 5
    pysdrlib record udpiq://:5004 -f ci16 --arg sample_format=ci16 --rate 2e6 -o out.sigmf -t 5
    pysdrlib record <driver> --set rx_lna_gain=16 -o out.cfile -t 5
    pysdrlib record <driver> --freq 100e6 --rate 2e6 -o out.cfile         # until Ctrl-C
    pysdrlib record <driver> --freq 2.4e9 -c 0,1 -o out.sigmf -t 5        # two channels: out-ch0, out-ch1

Recordings are complex64 (GNU Radio `.cfile`) unless the output's extension or `-f` picks another format (ci16, ci8,
cu8...), always with their metadata (SigMF): the rate, frequency, retunes, lost samples and how the radio received.
`-o cap` or `-o cap.sigmf` writes cap.sigmf-data and cap.sigmf-meta; `-o cap.cu8` writes the samples to cap.cu8, as
other programs expect them, with cap.cu8.sigmf-meta beside it. `--no-sigmf` writes the samples alone. Numbers take units (`pysdrlib.units`): `--freq 433.92M --rate 250k -n 1M -t 5min --size 2GB`. A recording runs until Ctrl-C (or SIGTERM), or to the
first of `-n`, `-t` and `--size` (the sample file's size) when given. `--gain` is a fraction of the gain range, decibels
(`30dB`), `auto` or `auto-clip`: `Device.find_gain` measures the signal there is before recording starts. `auto` sets the
least gain with about the best SNR (`goal="snr"`): past the point where the front end's noise takes over, more gain only
adds distortion. `auto-clip` sets the highest gain that doesn't clip. Both stay `--headroom` dB under clipping (6 where
the signal comes and goes, else 0, unless given). A burst that misses the measurement isn't seen.

`-c 0,1` records several channels together, a file each. `--freq` and `--gain` apply to each (`auto` is found for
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
from ..recording import record
from ..status import Status, short


def apply_settings(dev, settings):
    """`options.apply_settings`, saying what each did, exiting on an error"""
    try:
        options.apply_settings(dev, settings, say=print)
    except ValueError as e:
        raise SystemExit(f"error: {e}")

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
                   help="file to record to, with its metadata beside it: NAME or NAME.sigmf records SigMF (NAME.sigmf-data "
                        "and NAME.sigmf-meta); NAME.cu8 (another extension) keeps the samples there, with NAME.cu8.sigmf-meta")
    p.add_argument("-f", "--format",
                   help="sample format of the file (default: what its extension names, e.g. .cs16, else cf32: two float32, a "
                        "GNU Radio .cfile): see pysdrlib.Formats, e.g. ci16, ci8, cu8; integer formats saturate at full scale")
    p.add_argument("--sigmf", action=argparse.BooleanOptionalAction,
                   help="--no-sigmf: the samples alone, no metadata (default: metadata, where the format has a SigMF name)")
    p.add_argument("--description", help="what the recording is (in its metadata)")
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
    options.add_tuning_args(p)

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
    from ..file.sigmf import is_sigmf
    fmt = _format(args)
    if args.size is not None and args.size < fmt.bytes:
        raise SystemExit(f"error: --size {args.size} bytes holds no {fmt.name} sample ({fmt.bytes} bytes)")
    asked = args.sigmf or (args.sigmf is None and is_sigmf(args.output))
    if asked and fmt.sigmf is None:
        raise SystemExit(f"error: SigMF has no datatype for {fmt.name}: give --no-sigmf for the samples alone")
    metadata = asked or (args.sigmf is None and fmt.sigmf is not None)
    if getattr(args, "description", None) is not None and not metadata:
        raise SystemExit("error: --description goes in the metadata, which isn't written (--no-sigmf, or a format SigMF has no name for)")
    if not metadata and args.sigmf is None:
        print(f"note: SigMF has no datatype for {fmt.name}: the samples alone, no metadata", file=sys.stderr)

def check(args):
    """What is wrong with the options, found before a radio is opened"""
    check_output(args)
    try:
        options.check_tuning(args)
    except ValueError as e:
        raise SystemExit(f"error: {e}")

def configure_and_record(dev, args):
    """Configure the opened radio as the options say (`options.tune`), then record it"""
    try:
        options.tune(dev, args, args.channel, timeout=args.timeout, say=lambda line: print(line, flush=True))
    except ValueError as e:
        raise SystemExit(f"error: {e}")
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
                   timeout=args.timeout, sigmf=args.sigmf,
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
        except (TypeError, OverflowError) as e:   # an --init or --arg the driver doesn't take, a number out of range
            raise SystemExit(f"error: {e}")
        try:
            configure_and_record(dev, args)
        finally:
            if dev.state["open"]:
                dev.close()   # (a server's radio that was hosted already stays there)
    except (err.Error, OSError, ValueError, ImportError) as e:
        raise SystemExit(f"error: {e}")
    return 0
