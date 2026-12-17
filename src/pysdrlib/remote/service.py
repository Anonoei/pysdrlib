"""`pysdrlib server --config FILE` and `pysdrlib server --install-service`: a server's options in a file, and the server
as a service (systemd on Linux, a scheduled task on Windows)

    pysdrlib server --config /etc/pysdrlib/server.toml
    pysdrlib server --lan --install-service              # starts at boot, run as you (Linux asks sudo)
    pysdrlib server --lan --install-service --user       # starts when you log in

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

On Windows the service is a task of the Task Scheduler named `pysdrlib`, made from an administrator terminal. It starts
at boot as you, with no login and no stored password, and is started again within a minute if it stops. With nowhere for its output to go, it logs to a file
(`--log-file`, default `%LOCALAPPDATA%\\pysdrlib\\server.log`). The task has no memory limit.
"""
import getpass
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

from .. import _env

SYSTEM_UNIT = Path("/etc/systemd/system/pysdrlib.service")
OWN = ("--install-service", "--user")   # the options that install, not the server's own
PATHS = ("--config", "--log-file")      # the options whose paths a service needs in full
MEMINFO = Path("/proc/meminfo")
TASK = "pysdrlib"      # the Windows scheduled task's name


def user_unit() -> Path:
    return Path(_env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd" / "user" / "pysdrlib.service"


def config_args(path) -> list:
    """The command line options a config file stands for. Raises SystemExit saying what is wrong with it"""
    try:
        import tomllib
    except ImportError:   # Python 3.10
        import tomli as tomllib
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
    """argv (after `server`) without the install options, the --config and --log-file paths made absolute"""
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
        if a in PATHS and i + 1 < len(argv):
            out += [a, str(Path(argv[i + 1]).resolve())]
            i += 2
            continue
        flag, eq, value = a.partition("=")
        if eq and flag in PATHS:
            a = f"{flag}={Path(value).resolve()}"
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


def log_file() -> Path:
    """Where a Windows task's server logs, unless its options say"""
    return Path(_env.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "pysdrlib" / "server.log"


def task(argv: list, user: str, at_logon: bool) -> str:
    """The Windows task that runs `pysdrlib server` with `argv` (the server's options), as `user` (MACHINE\\name):
    started at boot with no login (S4U: no password is stored), or `at_logon` when the user logs in. A trigger a minute
    starts it again after it stops (Task Scheduler's own "restart on failure" ignores a program that exits with an error);
    it does nothing while the server runs"""
    python = Path(sys.executable)
    if at_logon:   # (pythonw: no console window on the desktop)
        python = python.with_name("pythonw.exe")
    arguments = subprocess.list2cmdline(["-m", "pysdrlib", "server", *argv])
    who = f"<UserId>{escape(user)}</UserId>"
    trigger = f"<LogonTrigger>{who}</LogonTrigger>" if at_logon else "<BootTrigger/>"
    trigger += ("<TimeTrigger><Repetition><Interval>PT1M</Interval></Repetition>"
                "<StartBoundary>2000-01-01T00:00:00</StartBoundary></TimeTrigger>")
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>pysdrlib SDR server</Description></RegistrationInfo>
  <Triggers>{trigger}</Triggers>
  <Principals>
    <Principal id="Author">{who}<LogonType>{"InteractiveToken" if at_logon else "S4U"}</LogonType></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(python))}</Command>
      <Arguments>{escape(arguments)}</Arguments>
      <WorkingDirectory>{escape(str(Path.home()))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _is_admin() -> bool:
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def _parsed(options: list) -> tuple:
    """(what `pysdrlib server` makes of `options`, its C2 endpoint, its device ports): a wrong option fails here, at
    installation, not in a task nobody is watching"""
    import argparse

    from . import cli
    parser = argparse.ArgumentParser(prog="pysdrlib")
    cli.add_parsers(parser.add_subparsers())
    args = parser.parse_args(expand(["server", *options]))
    return (args, *cli.server_endpoints(args))


def _firewall(args, bind: str, ports) -> list:
    """What to say about Windows' firewall, which lets no one in to a task by itself (nothing for a server of this
    machine only)"""
    scheme, _, rest = bind.partition("://")
    host, _, port = rest.rpartition(":")
    if scheme != "tcp" or host.startswith("127.") or host == "localhost":
        return []
    rule = "  New-NetFirewallRule -Direction Inbound -Action Allow -Profile Private,Domain -DisplayName"
    # (--port-range any: no ports to name, so the program; a venv's python.exe runs the one it was made from)
    tcp = f"-LocalPort {port},{ports[0]}-{ports[1]}" if ports else f"-Program '{getattr(sys, '_base_executable', sys.executable)}'"
    out = ["let the network in (once, in an administrator PowerShell):",
           f"{rule} pysdrlib -Protocol TCP {tcp}"]
    if args.lan or args.advertise:
        out.append(f"{rule} pysdrlib-mDNS -Protocol UDP -LocalPort 5353")
    return out


def _install_task(argv: list) -> int:
    """`install` on Windows: make the scheduled task and say how to start it"""
    if _memory_max(argv):
        print("error: --memory-max is a systemd limit: a Windows task has none", file=sys.stderr)
        return 1
    at_logon = "--user" in argv
    if not at_logon and not _is_admin():
        print("error: a task that starts at boot takes an administrator terminal (or --user for one that starts when "
              "you log in)", file=sys.stderr)
        return 1
    options = _server_options(argv)
    args, bind, ports = _parsed(options)
    log = args.log_file or str(log_file())
    if not args.log_file:
        options += ["--log-file", log]
    user = subprocess.run(["whoami"], capture_output=True, text=True, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as folder:
        xml = Path(folder) / "task.xml"
        xml.write_text(task(options, user, at_logon), encoding="utf-16")
        code = subprocess.run(["schtasks", "/Create", "/TN", TASK, "/XML", str(xml), "/F"]).returncode
    if code:
        return code
    print(f"made the task {TASK!r} (runs as {user}, {'when you log in' if at_logon else 'at boot'})")
    print(f"start it now:              schtasks /Run /TN {TASK}")
    print(f"its log, in PowerShell:    Get-Content -Wait -Tail 20 '{log}'")
    print(f"stop it, in PowerShell:    Disable-ScheduledTask {TASK}; Stop-ScheduledTask {TASK}")
    print(f"start it again:            Enable-ScheduledTask {TASK}; Start-ScheduledTask {TASK}")
    print(f"remove it:                 schtasks /Delete /TN {TASK} /F")
    for line in _firewall(args, bind, ports):
        print(line)
    return 0


def install(argv: list) -> int:
    """`pysdrlib server ... --install-service [--user]` (argv: what follows `server`): write the unit (on Windows, make
    the task) and say how to start it. A system service, asked for by a user, runs this again through sudo"""
    if sys.platform == "win32":
        return _install_task(argv)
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
