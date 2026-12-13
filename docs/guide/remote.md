# Remote radios

Host radios on one machine and use them from another, or share one radio between several programs on the same
machine (`pip install pysdrlib[remote]`). A remote device is a normal `Device`. The reference (ownership, need/want
matching, shared memory, relays, wire formats, monitoring counters, security) is the
[`pysdrlib.remote`](../api/remote.md) page.

!!! warning
    There is no authentication or encryption. Anyone who can reach a server can list its devices, receive samples
    and claim any uncontrolled device. The server binds to `127.0.0.1` unless told otherwise; bind it to a network
    only if you trust that network, or tunnel the ports (SSH, a VPN).

## Quick start

On the machine with the radios:
```
pysdrlib server --lan                    # serve the network ([Running a server](server.md): as a service, a config file)
```
From anywhere that can reach it:
```
pysdrlib client host list                # its radios: free, or who has them and where they are tuned
pysdrlib client host rx hackrf --freq 100e6 --rate 10e6 -t 5 -o out.cfile
pysdrlib client list                     # a server on this machine (or the one in PYSDRLIB_SERVERS)
```

A server is named as `host`, `host:port` or `tcp://host:port`, on the command line and in Python alike. One that doesn't
answer is told apart: nothing listens there (is it running? started with `--lan`?), the host can't be reached (a
firewall, the wrong address), or the port is another program's.

From Python (here with the server in the same process, on the simulated radio):

```python
--8<-- "examples/remote.py:server"
```

```python
--8<-- "examples/remote.py:connect"
```

```python
--8<-- "examples/remote.py:client"
```

The first client to open a device *type* controls it. Others attach to its *id* (`sim-0`, `hackrf-0`) as viewers:
they receive the same stream but can't change it. `claim=True` (or `sdr.claim()`) takes control of a device nobody
controls. A program on the server's machine takes samples through shared memory, so five readers cost little more than
one.

Every controller and viewer has to give the server its name: `pysdrlib.open(..., program="pyspecan")`, or `--program` on
the command line. Without one the library uses the script's name, and a request that arrives with none is refused. The
server's log and `list` show the name, and the log adds the client's address.

A controller the server stops hearing from (longer than `--lease`) loses control: transmitting stops, and receiving goes
on for whoever listens. If it is heard from again within two minutes (a network outage) and nobody has claimed the
radio, it has control back without asking. Past that, `is_controller` turns False and `write` raises
`err.NotController`; `sdr.claim()` takes control again if nobody else has.

`pysdrlib.open("host/hackrf", reconnect=True)` (or `RemoteDevice(..., reconnect=True)`) also outlives the server: when a
read finds the server gone (restarted, or unreachable for longer than the stall check), it opens the same radio again,
makes the settings it had made again, and starts receiving if it was. The read goes on, the new stream starting with
an Event `"reconnect"` (its value: the seconds it took). It keeps trying for a minute before raising `err.Lost`.

A radio a client opened is closed when that client's session ends. The client closes it itself when its program exits,
fails, or gets Ctrl+C, SIGTERM or SIGHUP. If it is killed outright or its machine vanishes, the server closes the radio
once nobody has controlled or watched it for `--lease` seconds, and sooner if another client asks for it. Devices the
server was started with (`--open`) stay.

## Letting the server pick

```python
sdr = pysdrlib.open(f"{addr}/", program="pyspecan",
                    need={"freq": 433e6, "rate": 2e6},           # a radio that cannot do this is no use to me
                    want={"freq": 433.92e6, "rate": 10e6})       # and of those, the nearest to this is best
sdr.id, sdr.granted                                                  # which radio, and what it can do nearest to `want`

sdr = pysdrlib.open(f"{addr}/hackrf", serial="0000...c3", program="recorder")      # a specific unit
sdr = pysdrlib.open(f"{addr}/", label="RX-888", program="recorder")            # a unit whose label contains this
```

`program` is shown next to the radio you control (`pysdrlib client ADDRESS list`), so someone who finds a radio busy can
see who has it.

## Running a server

Options, a systemd service, monitoring and upgrading: [Running a server](server.md).

## Antennas and converters

`pysdrlib server --frontends FILE` says what sits between each radio and the air (an LNB, an upconverter and its power
amplifier, the antenna), so clients ask for over-the-air frequencies: see [Antennas and converters](frontends.md).

## Finding servers

```
pysdrlib server --lan                                              # announce over mDNS (--advertise-name NAME)
pysdrlib discover --list                                            # every server announcing itself, and what each has
```
```python
for s in pysdrlib.remote.discover(timeout=2):                       # [{"name", "address", "addresses", "kind", ...}]
    with Client(s["address"]) as c:
        print(s["name"], c.types(), c.list(), c.available())

sdr = pysdrlib.open("*/", need={"freq": 433e6, "rate": 2e6})           # */: the best radio of every server found
sdr = pysdrlib.open("*/hackrf")                                      # a server with a HackRF attached
```

A program that shows the servers as they come and go keeps listening with a `Browser`, rather than calling
`discover` again and again:

```python
from pysdrlib.remote import Browser

with Browser(on_change=lambda servers: print([s["name"] for s in servers])) as browser:
    ...
    browser.servers()                                                 # who is there now, without waiting
```

## Radios as they are plugged in and out

`pysdrlib.RadioBrowser` does for radios what `Browser` does for servers: it lists the radios here and on the servers, and
calls `on_change(radios, changes)` when one comes or goes, so a radio picker stays right.

```python
import pysdrlib

def changed(radios, changes):
    for what, radio in changes:                      # "attached", "detached" or "changed"
        print(what, radio.target)

with pysdrlib.RadioBrowser(on_change=changed, servers=["radiohost"]) as radios:
    radios.list()                                     # the radios now; radios.refresh() looks at once
```

A program that shows the list builds it with `RadioBrowser(on_change=..., on_error=..., block=False, announced=True)`: the first
listing arrives in `on_change` from the browser's thread (an unreachable server doesn't hold the caller up), servers announcing
themselves are included, and `on_error(errors)` says when a server stops or starts answering. `set_servers`, `add_server` and
`remove_server` change what is asked while it runs; `pause()` and `resume()` stop and restart the looking; `revision` moves
when `list()` or `errors` would differ.

On Linux and Windows a USB plug or unplug is noticed at once; elsewhere, and in a container (which is not told), radios are looked
at every `settings.radios.INTERVAL` seconds. A server does the same on its side, so what a client sees is as fresh as the
server's scan (`--scan-interval`) or its USB events. Ask `pysdrlib.has("RadioBrowser")` before using it.

One string can name several servers to pick among: `pysdrlib.open("radiohost,lab:5556/")` (`"a,b/<driver>"` too) is
`open("*/", servers=["radiohost", "lab:5556"])`, and `--remote` given twice does the same. `open("*/", watch=True)` looks at
a radio one of them hosts, the one receiving first.

A program that only watches (it does not read the stream) hears the controls its controller sets, while a stream runs too:
`sdr.on_event(callback, kinds={"gain", "freq"})` is called from the server's news, and `get_controls_revision()` moves.

`PYSDRLIB_SERVERS` lists the servers `pysdrlib.discover()` and `pysdrlib ls --servers` ask by default. `PYSDRLIB_RADIO=radiohost/` points every program that opens "a radio" (`pysdrlib.open()`, or a command given none) at a server's.

## Sharing a radio between programs on one machine

Run `pysdrlib server --bind ipc:///tmp/pysdrlib` next to the radio and let each program connect to it. One controls it;
the others watch.

```python
sdr = pysdrlib.open("ipc:///tmp/pysdrlib/hackrf")                     # the one that tunes and records
sdr.initialize(freq=100e6, rate=10e6); sdr.start_rx()

view = pysdrlib.open(f"ipc:///tmp/pysdrlib/{sdr.id}")                  # another program: a spectrum display, say
x = view.read(65536)                                                    # the same stream, at its own pace
```

`pysdrlib.open("host/", watch=True)` takes the hosted radio that is receiving (any it hosts, when none is) without controlling it. A
remote device's `on_event` hears the controls the controller sets while nothing receives, from the server; while the controller
streams they come with the blocks, so a viewer that is not reading hears them at its next read.

The remote protocol is 9 in 0.11: a server and its clients move to it together (a mismatch is refused, naming the one to update).

## Relaying a radio on another machine

Several programs on a machine that is not the radio's would each pull their own copy of the stream across the
network. A relay takes it once and shares it locally:

```
pysdrlib relay tcp://radiohost:5555 hackrf-0                 # on this machine; then:
```
```python
sdr = pysdrlib.open("tcp://127.0.0.1:5556/hackrf-0", claim=True)    # the relay is at 127.0.0.1:5556 (--bind)
```

## Command line

```
pysdrlib server [--lan] [--bind ENDPOINT] [--port-range LOW-HIGH|any] [--config FILE] [--install-service [--user]] [--allow-tx] [--devices a,b] [--open TYPE[:KEY=VALUE,...]]... [--allow-arg TYPE:KEY,KEY]... [--max-devices N] [--frontends FILE] [--wire FMT] [--lease S] [--no-shm] [--advertise [--advertise-name NAME]] [--stats-interval S] [--log-file FILE] [-v]
pysdrlib relay ADDRESS (DEVICE | --open TYPE) [--bind ENDPOINT] [--control auto|yes|no] [--name ID] [--timeout S] [--lease S] [--no-shm] [--advertise [--advertise-name NAME]] [-v]
pysdrlib client [ADDRESS] [--timeout S] COMMAND
pysdrlib discover [--timeout S] [--list] [--all-versions]
```

| Client command | What it does |
| --- | --- |
| `list` | The devices the server hosts, the radios attached to it and not open, and the drivers it allows |
| `stats [DEVICE] [--json]` | What each hosted device has published, to how many subscribers, and what was lost |
| `info DEVICE` | A hosted device's capabilities, as JSON |
| `rx TYPE -o FILE [-f FORMAT] [--no-sigmf] [--description TEXT] [-n SAMPLES] [-t TIME] [--size SIZE]` | Open a device (`--arg KEY=VALUE` for its `open()`), configure it (`--freq`, `--rate`, `--gain` (a fraction, decibels like `30dB`, `auto` or `auto-clip`, with `--headroom DB`), `--set KEY=VALUE`, `--antenna NAME[,NAME]`, `-c 0,1` for a file per channel) and record |
| `watch DEVICE -o FILE [--description TEXT] [-n] [-t] [--size]` | Record from an already hosted device without controlling it |
| `set DEVICE KEY=VALUE...` | Change settings on a hosted device (takes control briefly) |
| `tx TYPE -i FILE` | Open a device, configure it (`--freq`, `--rate`, `--tx-gain` (a fraction, or decibels like `30dB`), `--set`) and transmit; `--loop` repeats |

- Recordings are raw `complex64` (GNU Radio `.cfile`) unless `-f FORMAT` picks another (`ci16`, `ci8`, `cu8`...).
  Integer formats saturate at full scale.
- An output ending in `.sigmf`, or `--sigmf`, records SigMF, with the sample rate, the frequency, every retune and
  where samples were lost.
- Transmit files are raw `complex64`.
- `--open TYPE:KEY=VALUE,...` (server) passes arguments to a device's `open()`: a recording to serve
  (`--open file:path=cap.sigmf,loop=true`), or a TCP stream's address (`--open tcpiq:host=10.0.0.5,port=1234`).
  `--arg KEY=VALUE` (client) does the same from a client, but a server refuses what names a host or a file unless its
  operator allows it (`--allow-arg tcpiq:host,port,sample_format`): see *Security* in the
  [`pysdrlib.remote`](../api/remote.md) page.
- A `serial` or `addr` is taken as text (`--arg serial=00000001` keeps its zeros) and may not contain `,` or `=`.
- `--port-range` limits the ports the per-device sockets use, which is what you open in a firewall.
- `python -m pysdrlib` is the same as the `pysdrlib` command.

A server transmits for clients only when started with `--allow-tx`. Transmitting is a real RF emission: start with `--tx-gain 0`, into a load or an antenna you are licensed to use.

## Running a server from Python

```python
from pysdrlib.remote import Server

server = Server("tcp://0.0.0.0:5555", port_range=(6000, 6100), devices=["hackrf", "rtl_sdr"], lease=15)
server.serve_forever()          # or server.start() ... server.stop()
```
