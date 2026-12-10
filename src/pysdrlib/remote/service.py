"""`pysdrlib server --config FILE` and `pysdrlib server --install-service`: a server's options in a file, and the server
as a systemd service

    pysdrlib server --config /etc/pysdrlib/server.toml
    pysdrlib server --lan --install-service              # a system service (asks sudo), run as you
    pysdrlib server --lan --install-service --user       # a user service (systemctl --user)

The file is TOML. Its keys are the server's options without the dashes, its values what they take:

    lan = true
    devices = ["hackrf", "uhd"]          # a list: a comma separated option takes it joined, a repeatable one repeated
    port-range = "6000-6100"
    lease = 30
    shm = false                          # --no-shm
    open = ["file:path=/srv/cap.sigmf,loop=true"]

Options given on the command line win over the file's. The service runs `pysdrlib server` with the options it was
installed with (a --config file by its full path, read at each start), restarting on failure, and may use half the
machine's memory (`--memory-max 4G`; `infinity` for no limit). A system service runs as
the user who ran sudo, so it opens the radios that user may open (`pysdrlib udev --install`).
"""
import getpass
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .. import _env

SYSTEM_UNIT = Path("/etc/systemd/system/pysdrlib.service")
OWN = ("--install-service", "--user")   # the options that install, not the server's own
MEMINFO = Path("/proc/meminfo")


def user_unit() -> Path:
    return Path(_env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / "pysdrlib.service"


def config_args(path) -> list:
    """The command line options a config file stands for. Raises SystemExit saying what is wrong with it"""
    import tomllib
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise SystemExit(f"error: --config {path}: {e.strerror}")
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"error: --config {path}: {e}")
    out = []
    for key, value in data.items():
        flag = "--" + key.replace("_", "-")
        if key in ("config", "install-service", "install_service", "user", "memory-max", "memory_max"):
            raise SystemExit(f"error: --config {path}: {key!r} doesn't go in the file")
        if isinstance(value, bool):
            if value:
                out.append(flag)
            elif key == "shm":
                out.append("--no-shm")
            continue
        if isinstance(value, dict):
            raise SystemExit(f"error: --config {path}: {key!r} is a table; options take a value or a list")
        values = value if isinstance(value, list) else [value]
        if key == "devices":   # (one option, comma separated)
            values = [",".join(map(str, values))]
        out += [x for v in values for x in (flag, str(v))]
    return out


def _config_path(argv) -> str | None:
    for i, a in enumerate(argv):
        if a == "--config" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--config="):
            return a.split("=", 1)[1]
    return None


def expand(argv: list) -> list:
    """`pysdrlib server` arguments with its --config file's options put first, so the command line's win"""
    path = _config_path(argv)
    if path is None:
        return list(argv)
    return [argv[0], *config_args(path), *argv[1:]]


def memory_max() -> str:
    """The service's default MemoryMax=: half this machine's memory (a client can make a server hold more than its
    radios need). In megabytes from /proc/meminfo, which says what a container has: systemd's own "50%" is of the
    host's. "50%" where it can't be read"""
    try:
        total = next(int(line.split()[1]) for line in MEMINFO.read_text().splitlines() if line.startswith("MemTotal:"))
    except (OSError, StopIteration, ValueError, IndexError):
        return "50%"
    return f"{total // 2048}M"   # (it is in kB)


def unit(argv: list, user: str | None, user_service: bool, limit: str | None = None) -> str:
    """The unit file that runs `pysdrlib server` with `argv` (the server's options)"""
    command = shlex.join([sys.executable, "-m", "pysdrlib", "server", *argv])
    service = ["[Service]", f"ExecStart={command}", "Restart=on-failure", "RestartSec=5", f"MemoryMax={limit or memory_max()}"]
    if user and not user_service:
        service.append(f"User={user}")
    return "\n".join(["[Unit]", "Description=pysdrlib SDR server", "After=network-online.target",
                      "Wants=network-online.target", "", *service, "",
                      "[Install]", f"WantedBy={'default.target' if user_service else 'multi-user.target'}", ""])


def _server_options(argv: list) -> list:
    """argv (after `server`) without the install options, a --config path made absolute"""
    out, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--memory-max":
            i += 2
            continue
        if a.startswith("--memory-max="):
            i += 1
            continue
        if a in OWN:
            i += 1
            continue
        if a == "--config" and i + 1 < len(argv):
            out += [a, str(Path(argv[i + 1]).resolve())]
            i += 2
            continue
        if a.startswith("--config="):
            a = "--config=" + str(Path(a.split("=", 1)[1]).resolve())
        out.append(a)
        i += 1
    return out


def _memory_max(argv: list) -> str | None:
    for i, a in enumerate(argv):
        if a == "--memory-max" and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith("--memory-max="):
            return a.split("=", 1)[1]
    return None


def install(argv: list) -> int:
    """`pysdrlib server ... --install-service [--user]` (argv: what follows `server`): write the unit and say how to
    start it. A system service, asked for by a user, runs this again through sudo"""
    if not sys.platform.startswith("linux") or shutil.which("systemctl") is None:
        print("error: --install-service writes a systemd unit: there is no systemd here", file=sys.stderr)
        return 1
    options = _server_options(argv)
    user_service = "--user" in argv
    ctl = "systemctl --user" if user_service else "systemctl"
    if user_service:
        path = user_unit()
    else:
        path = SYSTEM_UNIT
        if os.geteuid() != 0:
            if shutil.which("sudo") is None:
                print(f"error: writing {path} takes root (or --user for a user service)", file=sys.stderr)
                return 1
            command = [sys.executable, "-m", "pysdrlib", "server", *argv]
            print(f"writing {path} takes root: sudo {shlex.join(command)}", flush=True)
            return subprocess.run(["sudo", *command]).returncode
    owner = _env.get("SUDO_USER") or getpass.getuser()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(unit(options, None if owner == "root" else owner, user_service, _memory_max(argv)))
    print(f"wrote {path}" + ("" if user_service else f" (runs as {owner})"))
    print(f"start it now and at boot:  {ctl} daemon-reload && {ctl} enable --now pysdrlib")
    print(f"its log:                   journalctl {'--user-unit' if user_service else '-u'} pysdrlib -f")
    if user_service:
        print(f"to run without a login:    loginctl enable-linger {owner}")
    return 0
