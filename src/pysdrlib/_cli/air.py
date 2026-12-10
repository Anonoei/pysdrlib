"""`pysdrlib air`: the air of simulated radios in a process of its own

    pysdrlib air lab                          mix the air "lab" for every wall-clock receiver in it, until Ctrl+C
    pysdrlib air lab --latency 1ms --poll 1ms --channel mypkg.channels:Fading

Transmitters and receivers (`pysdrlib.open("sim", air="lab", ...)`) in any process use it while it runs, and mix for
themselves when it doesn't. See `pysdrlib.air`.
"""
import importlib

from .. import units


def add_arguments(sub):
    """Add the `air` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("air", help="run an air of simulated radios in a process of its own",
                       description=__doc__.split("\n\n")[0])
    p.add_argument("name", help="the air's name (letters, digits, _ and -)")
    p.add_argument("--directory", help="the shared-memory directory (default: $PYSDRLIB_SHM_DIR, else the temporary directory's pysdrlib-shm)")
    p.add_argument("--latency", type=units.parse_time, default=0.1, metavar="S", help="seconds receivers hear the air late (default %(default)s)")
    p.add_argument("--poll", type=units.parse_time, default=0.002, metavar="S", help="seconds between looks for new transmitters (default %(default)s)")
    p.add_argument("--lead", type=units.parse_time, metavar="S", help="seconds a transmitter runs ahead of now")
    p.add_argument("--channel", metavar="MODULE:NAME", help="the air's channel factory, one for each transmitter and receiver pair (see pysdrlib.air.Air)")
    return p


def _factory(text):
    """The channel factory "module:name" names, exiting with what is wrong with it"""
    module, _, attr = text.partition(":")
    if not (module and attr):
        raise SystemExit(f"error: --channel is MODULE:NAME, not {text!r}")
    try:
        found = getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as e:
        raise SystemExit(f"error: --channel {text}: {e}")
    if not callable(found):
        raise SystemExit(f"error: --channel {text} isn't something to call")
    return found


def run(args):
    from ..air.process import serve
    channel = None if args.channel is None else _factory(args.channel)
    try:
        serve(args.name, args.directory, latency=args.latency, poll=args.poll, lead=args.lead, channel=channel)
    except (ValueError, RuntimeError, OSError) as e:   # (a bad name, one running already, a directory it can't use)
        raise SystemExit(f"error: {e}")
    return 0
