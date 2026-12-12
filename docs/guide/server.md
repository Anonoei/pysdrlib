# Running a server

```
pysdrlib server --lan
```

`--lan` serves the network: it binds every interface (`tcp://0.0.0.0:5555`) and announces the server on the local
network (mDNS), so `pysdrlib discover` and `pysdrlib.open("*/")` find it. Without it a server serves only its own
machine (`tcp://127.0.0.1:5555`).

!!! warning
    There is no authentication or encryption: serve only a network you trust.

## Options

| Option | |
| --- | --- |
| `--lan` | Serve the network: bind every interface, and announce the server |
| `--bind ENDPOINT` | Default `tcp://127.0.0.1:5555` (this machine only) |
| `--port-range LOW-HIGH` | Ports of the device sockets, three a device, each the lowest free one. Default: from 10 above the bind port (5565-5660 for 5555 and 32 devices; 5556-5564 are left for a relay); `any`: whatever is free |
| `--allow-tx` | Let clients transmit. Without it every radio is hosted as one that only receives |
| `--devices a,b` | Drivers clients may open (`uhd`: `b210`, `x310` and `x410`). `tcpiq`, `udpiq` and `shm` are offered only when named here, with `--open` or with `--allow-arg` |
| `--frontends FILE` | [Ports, antennas and converters](frontends.md) |
| `--advertise` | Announce on the [local network](remote.md#finding-servers) (`--lan` does) |
| `--open TYPE:KEY=VALUE,...` | Open a device (or a [recording](files.md)) at startup |
| `--allow-arg TYPE:KEY,...` | Extra `open()` arguments clients may pass |
| `--lease S` | Seconds a silent controller keeps control, and an unused radio of a client stays open (default 15) |
| `--config FILE` | Options from a TOML file (below) |
| `--install-service [--user]` | Install this server, with these options, as a service that starts at boot: [systemd](#as-a-systemd-service) or [Windows](#on-windows) |
| `--log-file FILE` | Log to a file instead of the terminal; past 10 MB it moves to `FILE.1` |
| `-v` | Debug log |

`pysdrlib server --help` lists the rest.

A firewall lets in the bind port and the device ports: 5555 and 5565-5660 by default. Through SSH, forward the bind
port and as many device ports as the devices hosted need (three each, from 5565):

```
ssh -N -L 5555:localhost:5555 -L 5565:localhost:5565 -L 5566:localhost:5566 -L 5567:localhost:5567 radiohost
pysdrlib client list                 # the server through the tunnel, as if here
```

## A config file

```toml
# /etc/pysdrlib/server.toml
lan = true
devices = ["hackrf", "uhd"]
frontends = "/etc/pysdrlib/frontends.toml"
lease = 30
open = ["file:path=/srv/capture.sigmf,loop=true"]
```

`pysdrlib server --config /etc/pysdrlib/server.toml` reads it. Its keys are the options without their dashes. A list
gives a repeatable option once for each item, and `devices` joined with commas. `shm = false` is `--no-shm`. Options on
the command line win over the file's.

## As a systemd service

```
python -m venv ~/pysdrlib && ~/pysdrlib/bin/pip install "pysdrlib[remote]"
~/pysdrlib/bin/pysdrlib build hackrf          # each radio you have
~/pysdrlib/bin/pysdrlib udev --install        # so the service's user may open them
~/pysdrlib/bin/pysdrlib server --lan --install-service
sudo systemctl daemon-reload && sudo systemctl enable --now pysdrlib
journalctl -u pysdrlib -f
```

`--install-service` writes `/etc/systemd/system/pysdrlib.service` through sudo. The unit runs this Python's
`pysdrlib server` with the options given (a `--config` file by its full path, read at each start) as the user who
installed it, and restarts it on failure. `--user` installs a user service instead (`systemctl --user`;
`loginctl enable-linger` keeps it running without a login). Options and the frontends file are read at startup:
restart after changing them (this disconnects clients, and a client opened with `reconnect=True` reconnects).

## On Windows

Install [Python](https://www.python.org/downloads/windows/) 3.12 or later and Microsoft's
[Visual C++ Redistributable](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist). The wheel carries the
radios' libraries, so there is nothing to build. A radio needs the WinUSB driver: a HackRF gets it by itself, an RTL-SDR
needs [Zadig](https://zadig.akeo.ie/) ([Installing](installing.md)).

Then, in PowerShell run as administrator:

```powershell
py -m venv $HOME\pysdrlib
& $HOME\pysdrlib\Scripts\pip install "pysdrlib[remote]"
& $HOME\pysdrlib\Scripts\pysdrlib ls                        # your radios
& $HOME\pysdrlib\Scripts\pysdrlib server --lan --install-service
Start-ScheduledTask pysdrlib
```

Windows lets nothing in to a service by itself. Once, for a server of the network (`--install-service` prints these with
the server's ports):

```powershell
New-NetFirewallRule -Direction Inbound -Action Allow -Profile Private,Domain -DisplayName pysdrlib -Protocol TCP -LocalPort 5555,5565-5660
New-NetFirewallRule -Direction Inbound -Action Allow -Profile Private,Domain -DisplayName pysdrlib-mDNS -Protocol UDP -LocalPort 5353
```

The rules apply to networks Windows calls private (or a domain's): `Get-NetConnectionProfile` says what yours is, and
`Set-NetConnectionProfile -InterfaceAlias Ethernet -NetworkCategory Private` changes it.

The service is a [scheduled task](https://learn.microsoft.com/windows/win32/taskschd/task-scheduler-start-page) named
`pysdrlib`. It starts when the machine does, with nobody logged in, and runs as you without storing your password. If
the server stops, the task starts it again within a minute. `--user` makes one that starts when you log in instead, and
needs no administrator.

| | PowerShell |
| --- | --- |
| Is it running? | `Get-ScheduledTask pysdrlib` (`Running`), `& $HOME\pysdrlib\Scripts\pysdrlib client list` |
| Its log | `Get-Content -Wait -Tail 20 $env:LOCALAPPDATA\pysdrlib\server.log` |
| Stop it | `Disable-ScheduledTask pysdrlib; Stop-ScheduledTask pysdrlib` (disabled first, or it starts again) |
| Start it | `Enable-ScheduledTask pysdrlib; Start-ScheduledTask pysdrlib` |
| Change its options | Stop it, run `--install-service` again with the new ones, `Start-ScheduledTask pysdrlib` |
| Upgrade it | Stop it, `& $HOME\pysdrlib\Scripts\pip install -U "pysdrlib[remote]"`, start it |
| Remove it | Stop it, `Unregister-ScheduledTask pysdrlib`; the rules: `Remove-NetFirewallRule -DisplayName pysdrlib*` |

Stopping the task ends the server at once, without closing its radios or telling clients: check `client list` shows
nobody using it first. `Stop-ScheduledTask` returns before the server has gone, so one started straight after may find its
port still taken (the log says so): the task starts it at the next minute. A server also needs a machine that stays awake: `powercfg /change standby-timeout-ac 0` keeps it
from sleeping on mains power.

## In Docker

The repository's `docker/` folder has Dockerfiles and a `compose.yaml` for a server in a container: see [Docker](docker.md).

## Monitoring

```
pysdrlib client 192.168.1.10 list      # (on the server itself: pysdrlib client list)
pysdrlib client 192.168.1.10 stats
```

| Lost samples counted in | Problem |
| --- | --- |
| `device.missing` | The radio or its USB link |
| `device.dropped` | The server's host is too busy |
| `dropped_blocks` (a client's) | The network, or that client |

Each streaming device also gets a log line every `--stats-interval` seconds (60).

The log says who each client is: a client's program name (every controller and viewer has to send one: the client library
uses the script's name unless `program=` says otherwise) and its address, as in `hackrf-0: claimed by pyspecan at
10.0.0.4`; on a local socket it is the process, `pid 4242`. `list` and `stats` show it beside the controller's name. A viewer is
named when it attaches, and what it then subscribes to is not separately named, since the stream's sockets are anonymous.
A server started with `-v` also logs every request with its time.

## Upgrading

On Windows, see the table [above](#on-windows). Run the same version on server and clients. Check `list` shows nobody using it, then:

```
systemctl stop pysdrlib
/opt/pysdrlib/bin/pysdrlib update
/opt/pysdrlib/bin/pysdrlib build --all           # rebuilds missing or stale libraries
systemctl start pysdrlib
```

## From Python

See [Running a server from Python](remote.md#running-a-server-from-python).
