# Troubleshooting

## A radio isn't found

`pysdrlib ls` (and `pysdrlib client ADDRESS list`, on a server) lists a radio that is on the USB bus but that no
driver answered for (Linux), with the reason: its library isn't built, this user may not open it, or it didn't answer.
A radio that didn't answer is open in another program (named, where this user can see the process), or stuck. A B210 sticks after a program that was streaming from
it dies. `pysdrlib reset b210@SERIAL` (or the USB port `ls` shows, as `4-1`) resets it as if it were unplugged and
plugged in again; it refuses a radio a program has open, unless `--force`.

- `pysdrlib build` shows whether its library is there; `find()` skips drivers without one.
- Works only as root: add the udev rule on its page ([RTL-SDR](../api/rtl_sdr.md), [HackRF](../api/hackrf.md),
  [USRP](../api/uhd.md), [RX-888](../api/extio.md), [bladeRF](../api/bladerf.md)).
- Only one program (a server included) can hold a USB radio.
- Network radios need `find(addresses=[...])`.
- Debug logging (below) says why a driver was skipped.

## Lost samples

`sdr.stats` says which kind:

| Count | Meaning | Try |
| --- | --- | --- |
| `dropped` | Not read in time | Larger blocks, `read_into`, process on another thread |
| `missing` | The radio didn't deliver at its rate | A lower rate, another port or cable, USB 3 |

A USB radio's link is in `sdr.caps.info` (Linux): `usb_speed` ("high" is USB 2.0's 480 Mbit/s, "super" USB 3's) and
`usb_max_rate`, the most samples a second it carries of one channel. Setting a rate over that warns (`warn.SlowLink`):
a USB 3 radio in a USB 2 port, or behind a USB 2 hub, runs at USB 2's speed.

On a client, `dropped_blocks` is the network: try a narrower wire format (`--wire`, see [`pysdrlib.remote`](../api/remote.md)).

## Errors (`pysdrlib.err`)

| Error | Meaning | Do |
| --- | --- | --- |
| `NoDevice` | Nothing to open | See above; a server says why each radio was left out |
| `NotSupported` | No such control | Check `sdr.caps` |
| `InvalidValue` | Impossible value (or out of range with `strict`) | The message lists what is allowed |
| `NotOpen`, `NotStreaming` | Called too early | `open()`, `start_rx()` |
| `Timeout` | Not enough samples within `timeout` | Wait longer, check the rate |
| `StreamStalled` | The radio stopped delivering | Restart the stream, or reopen |
| `Lost` | The radio or server is gone | Reopen |
| `Dropped` | Lost samples, with `on_drop="raise"` | The exception carries the block |
| `Busy` | Controlled by another client, every such radio on a server is in use, or half-duplex | Wait, or attach as a viewer |
| `NotController` | A viewer tried to change something | `sdr.claim()` |
| `UnknownFormat` | A file's format isn't known | `File(path, "ci16")` |
| `ProtocolError`, `RemoteError` | Client/server mismatch or failure | Same version on both |

## Warnings and logging

```python
import logging, warnings, pysdrlib
logging.basicConfig(level=logging.DEBUG)                            # pysdrlib's log (server: -v)
warnings.filterwarnings("error", category=pysdrlib.warn._Warning)   # its warnings as errors
sdr.on_drop = "ignore"                                              # or "warn", "raise", a function
```

## Common surprises

- A spike mid-spectrum is the radio's LO: tune off it, set `sdr.dc_correction = True`, or give `sweep` an `offset`.
- A USRP's first open is slow (it loads its FPGA): a client waits up to 30 s for a server to open a radio
  (`remote.settings.client.OPEN_TIMEOUT`), whatever its `timeout`.
- A frontends file change needs a server restart. A server that refuses a key may be older than these docs.
- A mirrored spectrum: a converter with its LO above the signal (`get_rx_inverted()`).
- Two channels swapped: see [receive order](frontends.md#receive-order).

Report bugs on [GitHub](https://github.com/Anonoei/pysdrlib/issues) with the radio, `pysdrlib info` (its output), the OS, a short
script and the debug log.
