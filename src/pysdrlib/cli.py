"""The `pysdrlib` command (also `python -m pysdrlib`): sends each subcommand to the module that does it

    pysdrlib info                                        this installation, its libraries and radios (pysdrlib.info)
    pysdrlib bench                                       how fast this machine converts and records  (pysdrlib.bench)
    pysdrlib ls                                          the radios attached here                    (pysdrlib._cli.ls)
    pysdrlib reset b210@SERIAL                           USB-reset a stuck radio                     (pysdrlib._cli.reset)
    pysdrlib build uhd                                   build a driver's vendor library             (pysdrlib._ext.build)
    pysdrlib server --lan                                host the radios on this machine             (pysdrlib.remote.cli)
    pysdrlib relay host <driver>-0                       share a far radio with programs here        (pysdrlib.remote.cli)
    pysdrlib client host list                            use the radios of a server                  (pysdrlib.remote.cli)
    pysdrlib discover --list                             find servers on this network (mDNS)         (pysdrlib.remote.cli)
    pysdrlib play capture.sigmf [--serve ENDPOINT]       look at, play or serve a recording          (pysdrlib._cli.play)
    pysdrlib record <driver> -o out.sigmf -t 10          record from a radio to a file         (pysdrlib._cli.record)
    pysdrlib calibrate latency rx <driver>               measure a start's latency, kept in frontends.json   (pysdrlib._cli.calibrate)
    pysdrlib images                                      fetch FPGA/firmware images           (pysdrlib.images)
    pysdrlib udev                                        the udev rules USB radios need       (pysdrlib.udev)
    pysdrlib update                                      install the latest release                  (pysdrlib._update)
    pysdrlib completion bash                             a shell completion script                   (pysdrlib._cli.completion)

`info`, `bench`, `ls`, `reset`, `calibrate`, `build`, `play`, `record`, `update` and `completion` need nothing beyond pysdrlib (`play --serve` does); the others need pyzmq (`pip install pysdrlib[remote]`).
"""
import argparse
import importlib
import sys

# command -> the module with its `add_arguments` and `run`. None of them needs pyzmq
LOCAL = {"info": ".info", "bench": ".bench", "ls": "._cli.ls", "reset": "._cli.reset", "build": "._ext.build", "play": "._cli.play", "record": "._cli.record", "images": ".images", "udev": ".udev",
         "update": "._update", "completion": "._cli.completion", "air": "._cli.air", "calibrate": "._cli.calibrate"}
# These import neither numpy nor the device stack: their parser holds only their own command
LIGHT = ("build", "images", "udev", "update", "completion")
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
    from . import __version__
    parser = argparse.ArgumentParser(prog="pysdrlib", description="pysdrlib: build drivers' libraries, serve and use radios over a network")
    parser.add_argument("--version", action="version", version=f"pysdrlib {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    for name in [only] if only else LOCAL:
        _command(name).add_arguments(sub)
    parser.commands = sub.choices   # {command: its parser} (`pysdrlib completion`)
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
    typed = argv
    if first is None:   # (bare `pysdrlib`: what there is to do, not an error)
        build_parser().print_help()
        return 0
    if first in REMOTE_COMMANDS:
        remote, why = _remote()
        if remote is None:
            raise SystemExit(why)
        typed, argv = argv, remote.prepare(argv)
    args = build_parser(first if first in LIGHT else None).parse_args(argv)
    if args.command in LOCAL:
        # (`play --serve` is handed the server from here: the local commands don't import `remote`, which imports them)
        extra = {"server": _server_class} if args.command == "play" else {}
        raise SystemExit(_command(args.command).run(args, **extra))
    args.argv = typed[1:]   # (as typed: what `server --install-service` puts in the unit)
    _remote()[0].run(args)


if __name__ == "__main__":
    sys.exit(main())
