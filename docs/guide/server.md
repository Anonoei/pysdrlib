# Running a server

```
pysdrlib server --bind tcp://0.0.0.0:5555
```

!!! warning
    There is no authentication or encryption: bind only to a network you trust.

## Options

| Option | |
| --- | --- |
| `--bind ENDPOINT` | Default `tcp://127.0.0.1:5555` (this machine only) |
| `--port-range LOW-HIGH` | Ports of the per-device sockets: open these and the bind port in a firewall |
| `--devices a,b` | Drivers clients may open (`uhd`: `b210`, `x310` and `x410`) |
| `--frontends FILE` | [Ports, antennas and converters](frontends.md) |
| `--advertise` | Announce on the [local network](remote.md#finding-servers) |
| `--open TYPE:KEY=VALUE,...` | Open a device (or a [recording](files.md)) at startup |
| `--allow-arg TYPE:KEY,...` | Extra `open()` arguments clients may pass |
| `--lease S` | Seconds a silent controller keeps control, and an unused radio of a client stays open (default 15) |
| `-v` | Debug log |

`pysdrlib server --help` lists the rest.

## As a systemd service

```
python -m venv /opt/pysdrlib
/opt/pysdrlib/bin/pip install "pysdrlib[remote]"
/opt/pysdrlib/bin/pysdrlib build hackrf          # each radio you have
```

`/etc/systemd/system/pysdrlib.service`, with your address:

```ini
[Unit]
Description=pysdrlib SDR server
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/opt/pysdrlib/bin/pysdrlib server --bind tcp://192.168.1.10:5555 --port-range 6000-6100
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```
systemctl daemon-reload && systemctl enable --now pysdrlib
journalctl -u pysdrlib -f
```

This runs as root. With `User=`, that user needs [USB access](installing.md#per-radio). Options and the frontends file
are read at startup: restart after changing them (this disconnects clients).

## Monitoring

```
pysdrlib client tcp://192.168.1.10:5555 list      # the address bound
pysdrlib client tcp://192.168.1.10:5555 stats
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

Run the same version on server and clients. Check `list` shows nobody using it, then:

```
systemctl stop pysdrlib
/opt/pysdrlib/bin/pysdrlib update
/opt/pysdrlib/bin/pysdrlib build --all           # rebuilds missing or stale libraries
systemctl start pysdrlib
```

## From Python

See [Running a server from Python](remote.md#running-a-server-from-python).
