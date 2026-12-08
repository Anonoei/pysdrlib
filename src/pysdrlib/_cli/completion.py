"""`pysdrlib completion`: a shell completion script for the `pysdrlib` command

    pysdrlib completion bash > ~/.local/share/bash-completion/completions/pysdrlib
    pysdrlib completion zsh >> ~/.zshrc        # (through zsh's bashcompinit)
    eval "$(pysdrlib completion bash)"         # this shell only

It completes the commands, each command's options, and driver names where a command takes a radio (`record`,
`reset`). The script is made from this installation's commands and drivers: run it again after an upgrade.
"""
import re
import sys

TAKES_RADIO = ("record", "reset")


def _commands():
    """{command: [its options]} of the `pysdrlib` command"""
    from ..cli import build_parser
    commands = build_parser().commands
    return {name: sorted(set(re.findall(r"(?<![\w-])--[a-z][-a-z0-9]*", p.format_help()))) for name, p in commands.items()}


def script(shell: str = "bash") -> str:
    """The completion script for `shell` ("bash" or "zsh")"""
    from .. import devices
    commands = _commands()
    drivers = " ".join(sorted({*devices.ls(), *devices.families()}))
    cases = "\n".join(f"        {name}) words=\"{' '.join(opts)}{' ' + drivers if name in TAKES_RADIO else ''}\" ;;"
                      for name, opts in commands.items())
    body = f"""# pysdrlib completion ({shell}): made by `pysdrlib completion {shell}`
_pysdrlib() {{
    local cur=${{COMP_WORDS[COMP_CWORD]}} words
    if [ "$COMP_CWORD" -eq 1 ]; then
        COMPREPLY=($(compgen -W "{' '.join(commands)} --help --version" -- "$cur"))
        return
    fi
    case "${{COMP_WORDS[1]}}" in
{cases}
        *) words="" ;;
    esac
    COMPREPLY=($(compgen -W "$words" -- "$cur"))
}}
complete -o default -F _pysdrlib pysdrlib
"""
    if shell == "zsh":
        body = "autoload -U +X bashcompinit && bashcompinit\n" + body
    return body


def add_arguments(sub):
    """Add the `completion` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("completion", help="print a shell completion script (bash, zsh)",
                       description=__doc__.split("\n\n")[0])
    p.add_argument("shell", nargs="?", choices=["bash", "zsh"], default="bash", help="(default: %(default)s)")


def run(args) -> int:
    """`pysdrlib completion`: 0"""
    sys.stdout.write(script(args.shell))
    return 0
