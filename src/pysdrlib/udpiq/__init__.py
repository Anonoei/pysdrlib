"""Raw interleaved I/Q in UDP datagrams, received like a radio: a GNU Radio UDP sink, an FPGA or SDR that streams
over Ethernet, a script. It binds a port and listens, and is receive-only.

    sdr = pysdrlib.open("udpiq://:5004")                          # every interface, port 5004
    sdr = pysdrlib.open("udpiq://239.1.2.3:5004", sample_format="ci16")   # join a multicast group
    sdr = pysdrlib.open("udpiq", port=5004, sample_format="cu8")  # the same, by name

    sdr.initialize(freq=100e6, rate=2e6)     # says what the stream is; a stream can't be retuned from here
    sdr.start_rx()
    samples = sdr.read(65536, timeout=1.0)

## Receiving
- The datagrams are read on a thread from `open` to `close`, decoded to complex64 and queued. What arrives while not
  receiving (before `start_rx`, after `stop_rx`) is discarded, so a read starts with what is sent after `start_rx`.
- The bytes are cut into whole samples whatever the datagrams hold: a sample split across two keeps its first part
  until the rest comes. So a sender may send any datagram size.
- If Python doesn't read in time, the queue (0.5 s of the declared rate, at most 2^24 samples) drops the oldest
  samples, reported like any native device's drops (`on_drop`, default: the `Dropped` warning). The socket asks the
  system for a 4 MiB receive buffer: on Linux, `net.core.rmem_max` caps it.
- Datagrams the network or the kernel lost are not seen: UDP carries no count, so `RxMeta.gaps` can't show them.
- There is no stall watchdog, because the sender decides when to send: give `read` a `timeout` to bound a wait.
- `hw_time` of the first sample is when the first datagram arrived, less the samples it held.

## Opening
| `open(...)` | |
| --- | --- |
| `host` | The address to bind (default `0.0.0.0`, every interface; `127.0.0.1` keeps it local), or a multicast group (`224.0.0.0/4`) to join |
| `port` | The UDP port (default 5004; `0`: any free one, see `sdr.port`). One in use raises `err.NoDevice` (receivers of a multicast group share theirs) |
| `sample_format` | What the datagrams hold: a SigMF-style name (`"cf32"`, the default; `"ci16"`, `"ci8"`, `"cu8"`, `"cu16"`, `"ci32"`, `"cf64"`, `"cf16"`, `"ci4"`, optionally with `_be`; `pysdrlib.udpiq.FORMATS` lists them) or a `pysdrlib.base.convert.SampleFormat` |
| `interface` | The local address a multicast group is joined on (default `0.0.0.0`: the system's choice) |

A target string names it: `udpiq://:PORT` (every interface), `udpiq://HOST:PORT` (bind that address, or join that
group). `pysdrlib record udpiq://:5004 --rate 2e6 -o cap.sigmf` records one.

## Specs
- Frequency and sample rate: whatever the source sends. `freq` and `rate` are what you declare it to be.
- Gain: none (`rx_gain_stages()` is empty).
- `sdr.peer` is who sent the last datagram (`"host:port"`), and `sdr.datagrams` counts them since `open`, received or
  not.

## Notes
- There is no authentication: any host that can reach the port can send, and what it sends is read as samples. Bind
  `127.0.0.1`, or the one interface the sender is on, if that matters.
- It is not listed by `pysdrlib.find()`: there is nothing to enumerate.
- Python only: the socket is read with Python's own, so there is nothing to build. TCP is `pysdrlib.tcpiq`.
"""
from .udpiq import UdpIq
from ..base.convert import NAMES as FORMATS   # the sample_format names open() takes

Device = UdpIq
NEEDS_HARDWARE = False   # opens with no radio attached (`devices.needs_hardware`)

find = UdpIq.find   # a stream can't be enumerated: open it with pysdrlib.open("udpiq://:PORT")

__all__ = ["Device", "FORMATS", "UdpIq", "find"]
