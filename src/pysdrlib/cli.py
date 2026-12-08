"""The `pysdrlib` command (also `python -m pysdrlib`): sends each subcommand to the module that does it

    pysdrlib ls                                          the radios attached here                    (pysdrlib._cli.ls)
    pysdrlib reset b210@SERIAL                           USB-reset a stuck radio                     (pysdrlib._cli.reset)
    pysdrlib build uhd                                   build a driver's vendor library             (pysdrlib._ext.build)
    pysdrlib server --bind tcp://0.0.0.0:5555            host the radios on this machine             (pysdrlib.remote.cli)
    pysdrlib relay tcp://host:5555 <driver>-0          share a far radio with programs here        (pysdrlib.remote.cli)
    pysdrlib client tcp://host:5555 list                 use the radios of a server                  (pysdrlib.remote.cli)
    pysdrlib discover --list                             find servers on this network (mDNS)         (pysdrlib.remote.cli)
    pysdrlib play capture.sigmf [--serve ENDPOINT]       look at, play or serve a recording          (pysdrlib._cli.play)
    pysdrlib record <driver> -o out.sigmf -t 10          record from a radio to a file         (pysdrlib._cli.record)
    pysdrlib images                                      fetch FPGA/firmware images           (pysdrlib.images)
    pysdrlib udev                                        the udev rules USB radios need       (pysdrlib.udev)
    pysdrlib update                                      install the latest release                  (pysdrlib._update)

`ls`, `reset`, `build`, `play`, `record` and `update` need nothing beyond pysdrlib (`play --serve` does); the others need pyzmq (`pip install pysdrlib[remote]`).
"""
import argparse
import importlib
import sys

# command -> the module with its `add_arguments` and `run`. None of them needs pyzmq
LOCAL = {"ls": "._cli.ls", "reset": "._cli.reset", "build": "._ext.build", "play": "._cli.play", "record": "._cli.record", "images": ".images", "udev": ".udev",
         "update": "._update"}
# These import neither numpy nor the device stack: their parser holds only their own command
LIGHT = ("build", "images", "udev", "update")
REMOTE_COMMANDS = ("server", "relay", "client", "discover", "frontends")


def _command(name):
    return importlib.import_module(LOCAL[name], __package__)


def _remote():
    """(`remote.cli`, None), or (None, why it can't be imported) without pyzmq"""
    try:
        from .remote import cli as remote
    except ImportError as exc:
        if "pyzmq" not in str(exc):
            raise
        return None, str(exc)
    return remote, None


def _server_class():
    from .remote import Server
    return Server


def build_parser(only=None):
    """The `pysdrlib` argument parser, with the subcommands of every module (only: of that one local command)"""
    parser = argparse.ArgumentParser(prog="pysdrlib", description="pysdrlib: build drivers' libraries, serve and use radios over a network")
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in [only] if only else LOCAL:
        _command(name).add_arguments(sub)
    if only:
        return parser
    remote, _ = _remote()
    if remote is not None:
        remote.add_parsers(sub)
    else:
        for name in REMOTE_COMMANDS:   # listed by --help; `main` answers them before they are parsed
            sub.add_parser(name, help="needs pyzmq: pip install pysdrlib[remote]")
    return parser


def main(argv=None):
    """Entry point of the `pysdrlib` command"""
    argv = sys.argv[1:] if argv is None else list(argv)
    first = argv[0] if argv else None
    if first in REMOTE_COMMANDS and _remote()[0] is None:
        raise SystemExit(_remote()[1])
    args = build_parser(first if first in LIGHT else None).parse_args(argv)
    if args.mode in LOCAL:
        # (`play --serve` is handed the server from here: the local commands don't import `remote`, which imports them)
        extra = {"server": _server_class} if args.mode == "play" else {}
        raise SystemExit(_command(args.mode).run(args, **extra))
    _remote()[0].run(args)


if __name__ == "__main__":
    sys.exit(main())
