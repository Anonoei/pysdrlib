"""The `pysdrlib` command (also `python -m pysdrlib`): sends each subcommand to the module that does it

    pysdrlib build uhd                                   build a driver's vendor library             (pysdrlib._ext.build)
    pysdrlib server --bind tcp://0.0.0.0:5555            host the radios on this machine             (pysdrlib.remote.cli)
    pysdrlib relay tcp://host:5555 <driver>-0          share a far radio with programs here        (pysdrlib.remote.cli)
    pysdrlib client tcp://host:5555 list                 use the radios of a server                  (pysdrlib.remote.cli)
    pysdrlib discover --list                             find servers on this network (mDNS)         (pysdrlib.remote.cli)
    pysdrlib play capture.sigmf [--serve ENDPOINT]       look at, play or serve a recording          (pysdrlib.file.play)
    pysdrlib record <driver> -o out.sigmf -t 10          record from a radio here              (pysdrlib.file.record)
    pysdrlib images                                      fetch FPGA/firmware images           (pysdrlib.images)
    pysdrlib udev                                        the udev rules USB radios need       (pysdrlib.udev)
    pysdrlib update                                      install the latest release                  (pysdrlib._update)

`build`, `play`, `record` and `update` need nothing beyond pysdrlib (`play --serve` does); the others need pyzmq (`pip install pysdrlib[remote]`).
"""
import argparse
import sys

from . import _update, images, udev
from ._ext import build
from .file import play, record

try:
    from .remote import cli as remote
except ImportError as exc:
    if "pyzmq" not in str(exc):
        raise
    remote, NO_REMOTE = None, str(exc)   # without it the other commands still work

REMOTE_COMMANDS = ("server", "relay", "client", "discover")


def build_parser():
    """The `pysdrlib` argument parser, with the subcommands of every module"""
    parser = argparse.ArgumentParser(prog="pysdrlib", description="pysdrlib: build drivers' libraries, serve and use radios over a network")
    sub = parser.add_subparsers(dest="mode", required=True)
    build.add_arguments(sub)
    play.add_arguments(sub)
    record.add_arguments(sub)
    images.add_arguments(sub)
    udev.add_arguments(sub)
    _update.add_arguments(sub)
    if remote is not None:
        remote.add_parsers(sub)
    else:
        for name in REMOTE_COMMANDS:   # listed by --help; `main` answers them before they are parsed
            sub.add_parser(name, help="needs pyzmq: pip install pysdrlib[remote]")
    return parser


def main(argv=None):
    """Entry point of the `pysdrlib` command"""
    argv = sys.argv[1:] if argv is None else list(argv)
    if remote is None and argv and argv[0] in REMOTE_COMMANDS:
        raise SystemExit(NO_REMOTE)
    args = build_parser().parse_args(argv)
    if args.mode == "build":   # needs no pyzmq
        raise SystemExit(build.run(args))
    if args.mode == "play":
        raise SystemExit(play.run(args))
    if args.mode == "record":
        raise SystemExit(record.run(args))
    if args.mode == "images":
        raise SystemExit(images.run(args))
    if args.mode == "udev":
        raise SystemExit(udev.run(args))
    if args.mode == "update":
        raise SystemExit(_update.run(args))
    remote.run(args)


if __name__ == "__main__":
    sys.exit(main())
