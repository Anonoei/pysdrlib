"""`pysdrlib calibrate`: measure what a radio takes, once, and keep it where it is applied at every open

    pysdrlib calibrate latency rx hackrf                  how long a receive start takes to its first sample
    pysdrlib calibrate latency tx b210@31B92DD --freq 915M --tx-gain 0.2    how early a start by the computer's clock releases the transmit queue
    pysdrlib calibrate latency loopback b210 --freq 915M  the time a sample takes from the transmitter to the receiver
    pysdrlib calibrate latency rx hackrf --save /etc/pysdrlib/frontends.json      put it in the radio's entry
    pysdrlib calibrate tx b210                             the transmitter's I/Q balance and LO leakage

A start by the computer's clock (`start_rx(at=)`, `start_tx(at=)` on a radio with no clock of its own) is made early
by what the radio takes, which pysdrlib learns from the first start. A figure measured here and kept in the radio's
`frontends.json` entry (`rx_start_latency`, `tx_start_latency`: seconds) is there from the first start, with no learning.
`--save FILE` writes it into that file's entry for the radio (a JSON file; one with no entry for it gets one by serial),
and otherwise the figures are printed as the lines to add.

`latency tx` and `latency loopback` **transmit**, and need the receiver to hear the transmitter (a cable with an attenuator, or
an antenna beside another). Choose `--freq` where you may transmit, and keep `--tx-gain` low; an `--tx-gain` is a fraction of the
range or decibels. `latency tx` needs a radio with a clock to see the burst by (`caps.timed_tx`), so it shows what a start by the
computer's clock does on that radio; `latency rx` needs only the radio.
"""
import json
import sys

from .. import devices, err, options, units


def add_arguments(sub):
    p = sub.add_parser("calibrate", help="measure a radio's start latency and calibrate its transmitter",
                       description="Measure what a radio takes, once, and keep it in its frontends.json entry.")
    what = p.add_subparsers(dest="what", metavar="WHAT", required=True)
    latency = what.add_parser("latency", help="how long a start, or a sample through the radio, takes",
                              description="rx: the receive start to its first sample (any radio); tx: how early the transmit "
                                          "queue is released for a start by the computer's clock (a radio with a clock, in a loop); "
                                          "loopback: the transmit-to-receive time (a radio with a clock, in a loop)")
    latency.add_argument("kind", choices=("rx", "tx", "loopback"))
    tx = what.add_parser("tx", help="calibrate the transmitter's I/Q balance and LO leakage (it transmits a short tone)")
    for p in (latency, tx):
        options.add_device_args(p)
        p.add_argument("--freq", type=units.parse_hz, help="the frequency to measure at (a transmit one: where you may transmit)")
        p.add_argument("--rate", type=units.parse_hz, help="the sample rate to measure at (a figure holds for the rate it is measured at)")
    latency.add_argument("--repeat", type=int, default=None, help="runs (default 8 for rx, 5 for tx, 3 for loopback)")
    latency.add_argument("--tx-gain", type=units.parse_gain, default=0.1, help="the burst's gain, a fraction of the range or dB (default 0.1)")
    latency.add_argument("--rx-gain", type=units.parse_gain, default=0.3, help="receive gain for the burst (default 0.3)")
    latency.add_argument("--burst", type=units.parse_time, default=0.002, help="the burst's length (default 2ms)")
    latency.add_argument("--save", metavar="FILE", help="write the figures into this frontends JSON file")
    latency.add_argument("--timeout", type=float, default=10.0)


def _entry(data, dev, args):
    """The radio entry of a frontends file's data that matches the device (made, by serial, when there is none)"""
    serial = dev.caps.info.get("serial")
    serial = str(serial) if serial else None
    # (the name a file entry matches by: a client says what it asked the server for, a radio here its package: pysdrlib.uhd.uhd is "uhd")
    driver = getattr(dev, "type", None) if type(dev).__module__.startswith("pysdrlib.remote") else None
    driver = driver or type(dev).__module__.split(".")[1]
    for radio in data.setdefault("radio", []):
        if devices.is_a(driver, str(radio.get("driver"))) and str(radio.get("serial", "")).lower() == (serial or "").lower():
            return radio
    radio = {"driver": driver}
    if serial:
        radio["serial"] = serial
    data["radio"].append(radio)
    return radio


def save(path, dev, figures, args):
    """Put `figures` ({key: seconds}) in the matching radio entry of the JSON file `path`"""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except ValueError:
        raise SystemExit(f"error: {path} isn't JSON: add the lines above to it by hand")
    _entry(data, dev, args).update(figures)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    print(f"saved to {path}")


def _tune_loop(dev, args):
    freq = args.freq
    if freq is None:
        raise SystemExit("error: --freq: the frequency to transmit and receive on (one you may transmit on)")
    dev.initialize(freq=freq, rate=args.rate or dev.get_rx_sample_rate() or 1e6)
    dev.set_tx_freq(freq)
    dev.set_tx_gain(args.tx_gain)
    dev.set_rx_gain(args.rx_gain)


def run(args):
    try:
        dev = options.open_device(args, args.device)
    except (ValueError, err.Error) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        return _run(dev, args)
    except err.Error as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        dev.close()


def _run(dev, args):
    if args.what == "tx":
        if args.freq is not None:
            dev.set_tx_freq(args.freq)
        dev.calibrate_tx()
        print("transmitter calibrated")
        return 0
    figures = {}
    if args.kind == "rx":
        if args.freq is not None or args.rate is not None:
            dev.initialize(freq=args.freq, rate=args.rate)
        r = dev.measure_rx_start_latency(repeat=args.repeat or 8, timeout=args.timeout)
        print(f"receive start: {r['seconds'] * 1e3:.3f} ms to the first sample (the runs differ by {r['spread'] * 1e3:.3f} ms, at {r['rate'] / 1e6:g} MS/s)")
        figures["rx_start_latency"] = round(r["seconds"], 6)
    elif args.kind == "loopback":
        _tune_loop(dev, args)
        r = dev.measure_tx_rx_latency(args.burst, repeat=args.repeat or 3, timeout=args.timeout)
        print(f"transmit to receive: {r['seconds'] * 1e6:.1f} us ({r['samples']:.1f} samples at {r['rate'] / 1e6:g} MS/s; "
              f"the runs differ by {r['spread'] * 1e6:.2f} us, the burst stood {r['peak_db']:.0f} dB up)")
        print("(this is the radio's own time: `caps.tx_rx_latency`; not kept in frontends.json, it is measured at the rate used)")
    else:
        _tune_loop(dev, args)
        r = dev.measure_tx_start_latency(args.burst, repeat=args.repeat or 5, timeout=args.timeout)
        print(f"transmit start by the computer's clock: the burst was {r['error'] * 1e3:+.3f} ms late; queue released {r['seconds'] * 1e3:+.3f} ms early "
              f"(the runs differ by {r['spread'] * 1e3:.3f} ms; the clocks compared to "
              f"{r['clock_error'] * 1e6:.0f} us)")
        figures["tx_start_latency"] = round(r["seconds"], 6)
    if figures:
        print("frontends.json:", json.dumps(figures))
        if args.save:
            save(args.save, dev, figures, args)
    return 0
