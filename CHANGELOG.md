# Changelog

What changed in each release, newest first. Each release is tagged `vX.Y.Z` on GitHub, and the same version is on
PyPI.

## 0.11.1 (2026-12-17)

### Highlights

pysdrlib runs on Python 3.10 to 3.15 (it was 3.12 and newer), and a remote radio is freed when the program using it drops it.

### Added

- Python 3.10, 3.11 and 3.15, with wheels for each. On 3.10, `tomli` is installed with it, to read server config and
  frontends files.
- A driver skeleton from `python -m pysdrlib.scaffold` allows Python 3.10 and newer, as pysdrlib does.

### Fixed

- A remote device dropped without `close` could keep its radio held on the server until the program exited, if it was
  dropped while a heartbeat was waiting for the server's answer.
- A server's `list` shows a radio that only transmits with its transmit frequency and rate. It showed receive tuning the
  radio doesn't have.

## 0.11.0 (2026-12-13)

A program that shows a radio's controls, tracks its gain or sweeps across it stops working around what the library left to it:
a gain search no longer holds a lock inside `read`, controls say where they go and when they are used, and a change made
by a controller (a control, a gain, a retune, a sender's coming and going) reaches a listener without asking again on a timer.
`pysdrlib.has` and `pysdrlib.require_api` let a program ask for a call instead of pinning a release.

### Upgrading

- numpy 2.0 or newer is required (it is the oldest the tests run against), so that an extension built here loads with either 2.x.
- The remote protocol is 9 (calls were added: `tune_rx`, `is_rx_antenna_auto`, `get_controls_revision`...): upgrade servers
  and clients together.
- The value of a "gain" event (`RxMeta.events`, `on_event`) is the radio's total gain also when one stage changed (it was the
  stage's), and a gain change made with `flush=True` is an event, just past the flush. A program that read a stage's value from
  it reads `get_rx_gains_db()` for that.
- A rate change that the software DDC can't keep an offset (`set_rx_offset`) for keeps the frequency received: the radio retunes,
  where it used to take the offset off and move the centre.
- A program that runs on this release and an older one asks for what it uses (`pysdrlib.has("read.at_gain")`,
  `pysdrlib.require_api(2)`) and pins `pysdrlib>=0.11,<1`: calls are added with defaults and removed only after a release that warned.
- `UdpIq` no longer has a Python `sock` (the socket is the extension's): `port`, `peer` and `datagrams` say what it did.
- The compiled extension has to be built again for `fft`'s `simd=` (a source install does it; a wheel has it).

### Added

Radios
- `pysdrlib.RadioBrowser(on_change=...)` tells a program when a radio is plugged in or taken out, here or on a server, so a
  list of radios stays right: `on_change(radios, changes)` gets `("attached" | "detached" | "changed", radio)` pairs. It looks
  at once when Linux says a USB device came or went and otherwise every couple of seconds (`settings.radios`); a server that
  is slow to answer keeps its radios for a look or two before they are called gone. It follows Windows device changes too.
  It can start on its own thread (`block=False`), watch servers announcing themselves (`announced=True`), change its servers
  while it runs (`set_servers`, `add_server`, `remove_server`), be paused (`pause`, `resume`), report servers that fail or
  recover (`on_error`) and has a `revision` that moves when what it lists does.
- A server looks at its radios the moment Linux tells it a USB device came or went, not only every `--scan-interval`
  (a container is not told, and keeps to the interval). Its `list` reply carries a `revision` that changes when the radios do.

- `open("a,b/")` (and `"a,b/<driver>"`) picks among the servers named, as `open("*/", servers=[...])` does; `--remote` given twice
  does the same. `open("*/", watch=True)` looks at a radio one of the servers hosts, the one receiving first.
- `udpiq` reads its socket on a thread of the extension's, without the GIL, as `tcpiq` does: a fast stream no longer competes
  with the program's own threads for the interpreter. Its `peer` log line ("samples from ...") is gone; `peer` says it.
- `pysdrlib.get_include()` has `pysdrlib/convert/cpu.hpp` too: what the CPU can run (`hw::cpu().avx2`, `.avx512`; `hw::simd_level("MY_SIMD")`
  is the widest level capped by a variable of the program's own, `PYSDRLIB_SIMD` by default, and `HW_TARGET("avx2")` marks a
  function built for one), for a program that builds its own kernels with the same levels.
- `Device.now()` is the time `start_tx(at=)` and `start_rx(at=)` take, now: the radio's clock where it times transmits, else the
  computer's, so a program needs no `get_time()` for one radio and `time.time()` for another.
- `set_rx_sample_rate(rate, exact=True)` and `initialize(rate=..., exact_rate=True)` raise when the radio can only come near the
  rate (it keeps the one it had), instead of settling for the nearest.
- `set_rx_lo_offset("auto")` (and `initialize(lo_offset="auto")`) puts the LO just outside the band received, 0.6 of the rate off.
- The file radio takes `speed=` (and `pysdrlib play --speed`): the recording is played faster or slower, with its own rate and times.
- A viewer that does not read the stream hears the controls set while it runs (`on_event`), from the server's news, and
  `get_controls_revision` counts them.

Recording and gain
- `pysdrlib.record(..., stop=event)` ends the recording when a `threading.Event` is set.
- `read(count, progress=f)` reads a long block in pieces, calling `f(done, count, piece)` after each (True ends it early), and
  returns the whole; with `latest=True` the first piece is the newest there is.
- `find_gain(signal=(lo, hi), empty=(lo, hi))` finds the gain with the best SNR of one band over another that has none, less any
  line that shows in the empty band at some gains only (distortion and spurs); `report=True` has the empty band's floor at each.
- `sweep(keep=True)` holds the gain from tile to tile for a sweep that goes on: a tile that clips steps it down and is read
  again, and every few tiles a step up is tried. A sweep with `gain="auto"` reads a tile that clips again at a lower gain too.

Gain
- `set_rx_gain_mode("track", inline=False)` leaves the gain search to the program: `read` only notes that one is due
  (`track_due()`), and `track_gain()` runs it where the program can wait. A search is a few dozen reads of its own, which
  stalled whatever held a lock around `read` (a display and its controls) for its first block.
- `units.parse_gain`, `set_rx_gain` and `initialize(rx_gain=)` take `agc`, `track` and `track-clip` as well as `auto` and
  `auto-clip`. `units.GainMode`, `units.GainSearch` and `controls.Group` are the words of gain modes, searches and control groups
  as string enums (a plain string still equals one; `units.GAIN_SEARCHES`, `GAIN_MODES`).
- `find_gain(seconds=)` takes the length of each look in seconds, as `set_rx_gain_mode(seconds=)` does, and
  `initialize(lo_offset=, gain_seconds=, headroom_db=)` sets the LO offset before a gain is searched for.
- `get_rx_gain_headroom` / `set_rx_gain_headroom` keep a tracking mode's headroom, whatever the gain mode is. The `headroom_db`
  control sets it, and setting a gain mode through a control no longer drops it.
- `read(count, at_gain=dB)` puts every block on one gain: what was received while the gain changed (tracking, a search, another
  program) is scaled by each stretch's gain, so a signal that stays does not move as the gain follows it.

Controls
- A control (`pysdrlib.controls`) says where a program shows it: `group`, `advanced` and `when` (it is used only while another
  control has one of some values, as a manual gain is with the "manual" gain mode). A radio's own settings (`Setting`) declare
  theirs, which reach a client of a server too, and DDC, FPGA, PLL and the like keep their capitals in a setting's label.
- `controls.apply_noted` is `apply` with a note on what the radio made of a number ("asked 1.5 MHz, got 1.75 MHz").
- A `lo_offset` control (`set_rx_lo_offset`, where there is a software DDC), in the Tuning group, used while `set:ddc` is on.
- A control set on a radio is counted (`get_controls_revision`) and said to `on_event` by its control key (`ppm`, `clock`,
  `gain_mode`, `headroom_db`, `lo_offset`, `set:<name>`), in the stream where it is receiving. A remote device's `on_event` hears
  the ones set while nothing is receiving, from a thread of its own started with the first listener for a setting kind, so a
  program that asked for the controls on a timer can listen instead.
- `is_rx_antenna_auto()` says whether the frequency picks the antenna port (`get_rx_antenna` names the port in use either way),
  and the antenna control reads "auto".
- Text for what a program shows: `Device.describe_status()` (the clock, locks, temperature and transmitter calibration, as one
  line), `Device.describe_rx_antennas()` and `Radio.describe_antennas()` (a line a port, `RX2: ANT500 (Whip / monopole, 50 ohm) (in use)`).

Streams and tuning
- `tune_rx(freq)` centres the stream at a frequency the cheapest way: with the DDC where the band captured reaches it (no
  retune, no gap), else with a retune, and an automatic antenna port is picked again either way.
- `set_rx_channels(channels)` changes the channels of a running stream (stopped and started again, and put back if that
  fails; there is a gap), and `rate_warning(rate)` says in words what the radio cannot do at a rate.
- `stream(heard={"stall", "unlocked", ...})` gives each block the events of those kinds heard since the last one
  (`RxMeta.heard`, with the stream's `index`), and `stream(context=True)` puts `get_rx_context()` on `RxMeta.context` of each
  channel's first block and of any block a setting changed in (as of when the block was read; a piece `cut` at a retune says in its
  own `freq` and `rate` where it was), so a program places them without a listener or a question of its own.
- `RxMeta.join(pieces)` is the meta of blocks read one after another as one (gaps and events keep their place, samples missing
  between two pieces are a gap), and `RxGroup.read(latest=True)` reads the newest samples of every radio: what queued up is left
  out of each by the same time, so they stay aligned (`Aligned.skipped`).
- `RxGroup.tune(freq=, rate=)` sets the frequency and rate of every radio (one number, or one for each) and starts the group
  again together: a change to one radio's stream while the others run would leave them off each other's time.
- `sweep(..., like=channel)` sweeps a channel as another is received: it takes the other's antenna choice (auto stays auto) and
  gain. `sweep(meta=True)` says each step's `RxMeta.clip`, the share of its samples at full scale as read, before an `offset`
  shift (`clip` is new: `overload` stays the converter's, ahead of a DDC).
- `sweep` tunes the radio back to where it was when it ends (or its loop breaks; the settling is skipped where the stream goes on), and adds `channel` to a running stream that
  doesn't carry it (`set_rx_channels`: a gap in the stream, and the channel stays).
- `sweep(reduce=fn, block=n)` takes a step's dwell in blocks, for one too long to hold (tens of millions of samples): `fn` is given an iterator
  of the step's blocks (shifted back by `offset`) and what it returns is yielded in place of the samples, a spectrum summed over them,
  say. `gain="auto"` and `keep` still judge the step by the share of its samples that clipped, and read it again.
- `find_gain(signal=, empty=)` leaves DC and the LO's leakage out of both bands, as `goal="snr"` does, and `GainReport` says what it
  scored: `band_snr_db` (the signal band over the empty one at each gain) and `spur_db` (the line taken off each).
- `rx_antenna_info(auto=True)` (and `tx_antenna_info`) leads with an `"auto"` row, selected while the frequency picks the port,
  and each row has a `label`, the port as a line of text (`RX2: ANT500 (Whip / monopole, ...)`; the bare name when nothing is fitted).
- `stimulate(burst)` transmits a burst once, at the receive rate, and receives what comes back, started at a time of the
  radio's clock where it keeps one, so the delay is the same each time (over a server, the host-timed start of a radio with no
  clock is made early by the round trip to it).
- `pysdrlib.fft`'s `fft`, `ifft`, `rfft`, `irfft` and `framed_psd` take `simd=` ("generic", "avx2", "avx512"): a cap on the vector
  level for that call alone, where `set_simd` and `PYSDRLIB_SIMD` set it for the whole process. So do `SampleFormat`'s
  `to_complex64`, `decode_into`, `from_complex64` and `outside`. The software DDC runs on the radio's own thread and takes only
  the process's setting.
- `RxGroup.read(at_gain=)` puts every radio's samples on a gain (one number, or one for each), `RxMeta.gain_end_db` says the gain a
  `read(at_gain=)` block was received at, at its end, and `RxGroup.tune` puts the other radios back when one refuses. A remote
  device's `on_event` hears controls set while nothing receives, not those set while the controller streams and it does not read.
- `read(at_gain=, latest=True)` (and a block after a flushed change) stays on the gain asked for when a gain change was among the samples skipped.
- Every block read with `meta=True` has `RxMeta.gain_start_db` (the total gain at its first sample, following gain changes even among
  samples a `latest` read skipped), and `Device.put_on_gain(samples, meta, ref_db)` puts a block already read on a gain, for a program that
  also needs the samples as received. `RxMeta.join` takes `gain_end_db` from the last piece.
- A timed start already past raises `err.Late` (an `InvalidValue`, with `at` and `now`), `Device.write_burst(samples, at=None, channel=None)`
  transmits one burst whole, `record(channel=(0, 1), names=("H", "V"))` names the files by channel, `sweep(find={...})` gives each
  step's `find_gain` its options, and `pysdrlib.frontends.save(path, dev, ppm=, level=, lo=...)` writes measurements into the
  radio's entry of a frontends JSON file (`calibrate --save` uses it). `has("Device.tune_rx")` is `has("tune_rx")`.
- `set_gain_table(points)` (or a frontends entry's `gain_table`) says what gains really are, measured: `get_rx_gain_error_db` and
  `get_rx_gain_actual_db` give the error and the gain with it, interpolated between the gains measured at the frequency, and
  `put_on_gain(..., actual=True)` scales by it. The gain set and reported stays as it is.
- A name with a dot (`radiohost.lan`) is told to be a server's address, and `gain_seconds` / `find_gain(seconds=)` may look at up to 2^21 samples.
- `tune_rx` (with its flush) just before `start_rx` has its settling (`caps.retune_settle`) skipped from the start of the stream, as
  one made while receiving has.
- Over a server, a block's `gain_start_db` after a `latest` read comes from the gain as it was a quarter second ago (`settings.client.GAIN_CACHE`), not a request each read.
- `Device.can(what)` and `abilities()` say whether this radio can do something (`"rx"`, `"tx"`, `"stimulate"`, `"retune"`,
  `"lo_offset"`, `"timed_tx"`, `"hardware_time"`...), where `has()` says the library has the call.
- `Device.sample_time(meta, offset=0)` gives when a received sample arrived in the clock `start_tx(at=)` takes (the radio's where it
  times transmits, else the computer's `time.time()`; `RxMeta.time` is `time.monotonic()`), so "when it arrived plus a delay" is a time
  that can be started at.

Finding and opening radios
- `Request.resolved` is the target `open` would use (its own, else `$PYSDRLIB_RADIO`'s), without opening anything. `want` is
  ignored for a stream URL (`need` is still refused: a source that is one has nothing to choose among).
- A server with no hardware that opens one type opens it for a request with `need` or `want` too (`"host/"`), where it failed as
  "none attached".
- `open("radiohost/", watch=True)` looks at a radio the server already hosts: the one that is receiving, else any (with `claim`,
  one nobody controls); a server that hosts none opens a new one.
- `Device.eof` and `Device.port` are on every device (False and None where they mean nothing), `Radio.fixed` (and `caps.fixed`)
  says a radio's frequency and rate are its source's to say (a shared-memory stream), and `targets.is_server_address` tells
  `192.168.1.10:5555` from a driver: `open` and `options.request` answer one with "is a server, not a driver", naming what to write instead.
- `Browser.servers(wait=)` waits for a browser just made to hear its first answers, and `discover(errors=[])` without pyzmq lists
  the radios attached here and reports the servers it could not ask (it raised).
- `discover` and `servers` list a server once however it is named (`localhost`, `127.0.0.1`, or the address it announces itself
  on: `targets.same_server`, `distinct_servers`), and a radio with a serial that two servers reach once.
- A `tcpiq` device says to `on_event` that a sender connected, dropped or took over, that the server closed the stream, and that
  samples arrive at another rate than the one set (`peer_connected`, `peer_dropped`, `peer_takeover`, `peer_closed`, `peer_rate`: a listener added late hears a sender already
  connected, and a new rate is said again when the set rate changes).

Asking the library
- `pysdrlib.API_LEVEL` (2 here; 0.10.0 is 1) goes up whenever `Device`'s calls (or the fields and calls of the data classes and
  modules a program reads) change, and `pysdrlib.has("read.at_gain")`, `has("RxMeta.clip")` and `pysdrlib.require_api(2)` ask it.
- `Device.label` names a radio to a person (its description, or driver and serial; over a server, also its id and where), and
  `pysdrlib.CLIP_LEVEL` and `pysdrlib.format_antenna` are at the top level.
- The server image is also on Docker Hub (`anonoei/pysdrlib`), with the same tags as on ghcr.io.

### Fixed

- A wrong kind of argument is an `err.InvalidValue` or a `TypeError` saying what was expected, not an `AttributeError` or `OverflowError` from
  inside: `put_on_gain`, `sample_time` and `describe_status` given something else than an `RxMeta` or status, `set_ports` a non-dict, a channel
  that is not a number (`start_rx`, `set_rx_channels`), and `Sim.drop` an infinite or non-numeric count.
- Reading a `.sigmf-meta` with the wrong shape (`captures` null or not objects, a `core:sample_start` or `core:frequency` that is not a number or is
  out of range, `annotations` not a list, a non-numeric or non-finite `core:sample_rate`) is a `ValueError` naming the file and the field, not a
  `TypeError`, `AttributeError`, `OverflowError` or an accepted value.
- A timed `stimulate` on a busy computer starts again, further ahead, when the burst could not be written before it was due, so
  its delay is the same every time (it was late, and the delay moved). A simulated radio in an air raises `err.Late` for a
  burst written after its time, as a radio does, so the stimulus starts again, and its first block of a timed start comes a block
  after the start, as a radio's transfer does (a burst written meanwhile was missed on a busy computer).
- A host-timed `start_tx(at=)` far ahead no longer makes `stop_tx(drain=True)` or `write` report a stall while the queue is held back (and one too near says it will be late); the end of a `stream` over a lost server leaves the program's `err.Lost` in place, and `close` of a remote device whose server is gone no longer raises.
- `fft.set_simd(None)` puts back the `PYSDRLIB_SIMD` the environment had before it was first called, in place of removing the
  user's own.
- Closing a remote radio this client opened and then released closes it on the server (it took control back first).
- `options.request(args, "*/")` refused a target for any server, which `Request` and `open(servers=)` take.

## 0.10.0 (2026-12-11)

A program needs to know less about which radio it has, and a radio no longer goes somewhere other than where it was
put. The simulated radios and the air model much more.

### Upgrading

- The remote protocol is 8: upgrade servers and clients together.
- A server doesn't transmit for clients unless started with `--allow-tx` (`Server(allow_tx=True)`; a relay too): without
  it every radio is hosted as one that only receives.
- An installed service gets its memory limit when it is installed again (`pysdrlib server ... --install-service`).
- A server no longer offers `tcpiq`, `udpiq` or `shm` to clients unless the operator names them (`--devices`, `--open` or
  `--allow-arg`): they reach sockets of the server's machine and other programs' streams.
- In a source checkout run `pysdrlib build --all` after updating: it compiles the extensions again and rebuilds the
  vendor libraries, which are newer. Any other source install is built again by installing it; a wheel has both built.
- A bladeRF's FPGA image from `pysdrlib images` is now v0.16.0, which needs FX3 firmware 2.5 or later. Replace an image
  fetched before with `pysdrlib images bladerf --force`.
- A USRP X300/X310 needs UHD 4.10's FPGA image, and an X410 its filesystem image: those of 4.9 are refused. B2xx images
  are unchanged.

### Breaking

- A frequency the radio can't tune raises `err.InvalidValue`, whatever `strict` says (it was clamped with a warning:
  7 MHz on a B210 tuned 50 MHz). So does a transmit sample rate out of range. Gain, receive rate and filter are clamped as
  before, and receive rates the hardware can't make still come from the software DDC. A `shm` stream's frequency is its
  publisher's, so asking for another raises too.
- `"auto"` gain (`set_rx_gain`, `initialize`, `sweep`, `record`, `--gain`, the `gain` control) is now the least gain with
  about the best SNR, which was `"auto-snr"`. The highest gain that doesn't clip, `"auto"` before, is `"auto-clip"`, and
  `"auto-snr"` is gone. `find_gain()` itself is as before.
- The gain modes follow: `"track"` keeps the SNR gain up to date, which was `"track-snr"`, `"track-clip"` the highest
  that doesn't clip, `"track"` before, and `"track-snr"` is gone. A search for SNR takes more reads than one for
  clipping (the new `"auto"` and `"track"`).
- The radio's own gain control is the gain mode `"agc"` (was `"auto"`).
- Where the signal comes and goes, every gain search (`find_gain`, `"auto"`, `"auto-clip"`, tracking) now stays 6 dB under
  the highest gain that didn't clip. `headroom_db` defaults to None for that (it was 0); `headroom_db=0` is the highest.
- A USRP's `time()` is `get_time()`, and a bladeRF's sensor names are prefixed as a USRP's are
  (`mboard.rfic_temperature`, `mboard.pll_locked`).
- A `Sim` given a `seed` makes different (equally random) noise than before. The air and `Sim` need the `_samples`
  extension: there is no numpy fallback.
- A udpiq port already in use is refused (only receivers of a multicast group share one).
- The simulated radio's `channels` times `block_samples` is at most 4 Mi, and its channels share 32 Mi samples of queue.
- Arrays the extensions write into (`ShmRing.read`, `decode_into`...) must be contiguous complex64: others raise
  `TypeError` rather than being silently left unchanged.
- `close()` on a device that is closed does nothing (it raised `err.NotOpen`), as `File` and `FileSink` already did,
  and without their warning.

### Added

- The release workflow pushes the server image to `ghcr.io/anonoei/pysdrlib` (`X.Y.Z` and `latest`, amd64 and arm64) after
  PyPI has the release; the `Dockerfile`'s `PYSDRLIB_VERSION` build argument picks the release.

- `open(strict=True)` and `PYSDRLIB_STRICT=1` (every radio opened): a value out of range raises `err.InvalidValue`
  instead of being clamped with a warning. The two other places that held a value with a warning (an offset the DDC
  can't make, a LO offset the rate leaves no room for) follow `strict` too, and so does a call that changes nothing:
  `open`, `start_rx` or `start_tx` on one that is, `err.Busy`, and `stop_rx` or `stop_tx` on one that isn't,
  `err.NotStreaming` (a warning in the log otherwise, as before). A server's clients may pass `strict`.
- A page of the guide, Radios side by side (`tools/gen_radios.py`, checked by a test): what each driver declares,
  its loss detection and clock, and its transmit pipeline. `sdr.tx_pipeline()` gives the queue, in-flight and tail
  delays of a radio that transmits as one dict, in seconds, the same three on every radio (`TX_BUFFER_SECONDS` is the
  base class's now). A USRP's `CAPS` declares its clock and timed starts.
- A page of the guide, Contracts, says which calls of `Device` wait, which errors they raise and which values they
  clamp; it is generated from the code (`tools/gen_contracts.py`) and checked by a test.
- `start_rx_at(at)` and `start_tx_at(at)` on every radio (`start_rx(at=)` and `start_tx(at=)`). One with no clock of its
  own (not `caps.timed_start` / `caps.timed_tx`) starts by the computer's (`time.time()`); it raised `err.NotSupported`.
  The extension does the timing, without the GIL: receiving starts to the microsecond, early by what the radio took
  from `start_rx` to its first samples last time (`rx_start_latency`, learned at every start, smoothed), and
  transmitting is started at once with the queue held back until `at` less what the vendor library and USB hold
  (`tx_pipeline`), so the first sample written leaves then. A USRP is as before, to the sample.
  Over a server the client finds the server's clock (`sync_clock()`, an NTP-style exchange; the new `time` op) and puts
  `at` in it, and its timeout allows for the wait.
- `pysdrlib calibrate latency rx|tx|loopback` measures what a radio takes once, so that nothing has to be learned at the
  first start: `rx` (any radio) how long a receive start takes to its first sample (`measure_rx_start_latency`), `tx`
  (a radio with a clock, its transmitter heard by its receiver) how early a transmit start by the computer's clock
  releases the queue (`measure_tx_start_latency`; measured on a B210 through a server: a start by the
  computer's clock leaves 2.15 ms after the queue is released, within 0.04 ms between runs), and `loopback` the transmit-to-receive time.
  `--save FILE` puts the figure in the radio's entry of a `frontends.json` (`rx_start_latency`, `tx_start_latency`, seconds),
  which a server applies at every open (`set_start_latency(rx=, tx=)`; a client reads them with `rx_start_latency` and
  `tx_start_latency`, and `--save` finds a family's entry such as `uhd` for a `b210`); `pysdrlib calibrate tx` is `calibrate_tx`.
- Loss detection of a radio with only the rate to go by (`loss_detection="rate_only"`: HackRF, RTL-SDR, RX-888, TCP and
  UDP I/Q) sees a lost transfer too: a shortfall of 2% of a window, not just 10%, counts when the window after it is
  not short and the stream has not made it up, so a late host that catches up, and a clock a few percent off, are not
  reported. The shortfall is still counted (`stats.missing`), not placed.
- `set_tx_freq`, `set_tx_gain`, `set_tx_gain_db` and each transmit stage's `set_tx_<stage>_gain` take `after_queued=True`: they wait until the samples already
  written have gone out (as `stop_tx(drain=True)` does) before the change, which otherwise lands ahead of them.
- `logger.attempt(log, call, default, what)`: `call()`, or `default` where it raises, logged at debug with its
  traceback. The failures a caller goes on past (a driver that can't load, a control that can't be read back, an
  RTL-SDR that has no gain table) show with `logging.basicConfig(level=logging.DEBUG)`.

`TxGroup` (`pysdrlib.group`): `RxGroup` for transmitting: two or more radios `start_tx(at=T)` together, `write` a block to each, `stop(drain=)`. It sends only what is written and refuses hardware unless allowed.

Transmit events: `on_event` hears "underrun" (samples of silence sent for want of writing, found while writing) and "tx_stall" (before `write` raises `err.StreamStalled`). A remote device's reference lock now comes with the stream (`RxMeta.ref_locked` is set without listening, and "unlocked"/"locked" are announced at the next read). The radio's locks are never polled on a timer for it: a server looks when a stream starts or a setting changes.

`FileSink` annotates a stretch whose reference clock was not locked (`RxMeta.ref_locked`: label "unlocked", from the block it was first seen not locked through the one it was locked again, or the end).

`RxMeta.ref_locked`: whether the reference clock was locked when a block was read, as the radio last said (the hardware gives no notice of a lock, so the radio is asked when something may have changed it: a stream starting, a setting changed, samples lost, and a server sends it with the stream; and on a 2 s timer only while a listener wants lock events). The simulated radio has `set_locked(ref=, lo=)` and `overload(share)` to make a lock change and an overload on demand, and takes `stall_timeout`.

`Device.on_event(callback)` (and `off_event`, and `Device.events`, the newest 100): what a receive stream reports as `RxEvent`s, called in the thread that read: "loss" (samples lost: one event for each gap, placed at the first sample after it), "overload" (a converter at full scale), a setting changed inside a block (`"freq"`, `"rate"`, `"gain"`, `"reconnect"`...: what `RxMeta.events` carries, at its stream index), "stall" (before `err.StreamStalled` is raised) and "unlocked"/"locked" (the reference or synthesizers: asked on triggers, and on a timer only while a listener wants these kinds). `on_event(callback, kinds=)` hears only those kinds (a program that reads `RxMeta.events` skips `SETTING_KINDS`, which it has with its samples). An `RxGroup` forwards its radios' events with `radio` set, and adds "misaligned".

`Device.status()`: one dict of what a radio is doing and how it is kept (streams, tuning, clock, locks, temperature, time, when its transmitter was calibrated, its tracking settings), the same keys on every radio. `set_tx_quality("clean")` makes `start_tx` calibrate the transmitter where the radio has a calibration (`caps.tx_calibration`) and it is 100 MHz or more from the last one, at the price of a carrier pulse at that start; the default, "quiet", never does (`calibrate_tx()` stays for doing it on purpose).

`pysdrlib.RxGroup` (`pysdrlib.group`): two or more open radios started at one time of their shared clock (`set_time` at the PPS, `start_rx(at=T)` on each) and read aligned, with each block's gaps kept and `Aligned.ok` saying whether they still cover the same instants. It runs on simulated radios in an air or hosted by a server, and refuses real hardware unless `allow_hardware=True`. Losses and misalignments are `RxEvent`s (`events`, `lost`, `on_event`), `resync()` starts the radios again together, and `read(seconds=)` and `Aligned.stack()` read radios at different rates and join blocks.

Measuring the stream:

- `tools/bench_retune.py` measures each attached radio's frequency hops and sample-rate changes: the call, how long the
  level takes to settle, a flushed step, a `sweep` (per step, MHz a second) and a stop and start (`--device`, `--rate`, `--steps`, `--sweep-steps`).
- `tools/bench_stream.py` measures each attached radio's stream by sample rate and by the length of its driver's USB
  transfers: start, a flushed gain step, samples from before a change that got through, read jitter, lost samples and
  CPU (`--device`, `--rates`, `--values`, `--load N`; saved per machine like the other benchmarks).
- The transfers are settings of each driver (`pysdrlib.<driver>.settings`, read when a stream starts, UHD's when the
  radio is opened): RTL-SDR, HackRF (through a patch of the vendored libhackrf), bladeRF, RX-888 (the transfers in flight,
  through a patch of its core) and UHD's receive frames. The defaults are the ones before, but for the RTL-SDR's and the
  HackRF's receive (32 KiB transfers, not 256: a flushed gain step takes 46 ms, not 91, with nothing lost).
  `tools/vendor.py` applies a recipe's `patches/` to a snapshot.

Finding servers:

- `pysdrlib.remote.Browser` listens for announced servers until closed: `servers()` lists them without waiting, and
  `on_change` hears them come and go. A server that vanishes without saying so is left out within seconds.
- `discover(zeroconf=True, errors=[])`, `remote.discover(errors=[])` and `pysdrlib.open("*/")` say which announced
  servers speak another protocol, and which side to update. They were left out without a word.

Knowing less about the radio:

- `set_rx_lo_offset(hz)` keeps the radio's LO away from the frequency received, out of the band: LO leakage and DC are no
  longer in the middle of the stream. The hardware runs faster and the software DDC brings the stream back. On a B210 it
  takes a rate the running master clock gives where one has room, so the stream doesn't stop for a clock change.
- `pysdrlib.get_include()`: C++ headers for a program that builds its own extension, today pysdrlib's FFT
  (`pysdrlib/fft/fft.hpp`: complex and real input, single and double precision, sizes with factors of 2, 3 and 5).
- `pysdrlib.fft`: that FFT for a Python program's own spectra. `fft`, `ifft`, `rfft` and `irfft` take numpy's arguments
  (`a, n=None, axis=-1, norm=None, out=None`) and do every row in one call, with the plans kept between calls, the GIL
  released and a big batch spread over a few threads (`set_threads(n)` bounds them for a program with its own, 1 for
  none). A length the kernel doesn't do (`fits(n)`, `next_size(n)`), or no compiled extension at all (`available()`), runs
  numpy's with the same results. `set_simd("generic")` runs the build for any CPU, to compare. `framed_psd(x, nfft, hop, window)` is the spectrum analyzer's loop in one call: the power (or the complex
  spectra, or the power added over the frames) of overlapping windowed frames of one block, read where they lie, 0 Hz in
  the middle. Measured against `numpy.fft`, one 1024-point transform takes a quarter of the time and a 4096-point one a
  fifth; the framed power of a block takes an eighth, and a twentieth with four threads.
- `framed_psd(output="db", floor=)`: the power in dB (the floor keeps an empty bin finite).
- `caps.loss_detection`: what a program can see of the samples a receive stream loses: "none", "rate_only" (the rate
  falls short), "partial" or "complete" (every gap is in `RxMeta.gaps`). USRPs, the simulated radio and replays are complete.
- `sensors()` names what every radio that has them reads the same way: `ref_locked`, `lo_locked`, `temperature` (°C) and
  `clock_source`; `caps.sensors` lists which. `get_clock_source()` reads the clock source back.
- `calibrate_tx()`: calibrate the transmitter at the frequency it is tuned to, when you ask (`caps.tx_calibration`; a B2xx
  has it, another radio raises `err.NotSupported`). It transmits the calibration tone, a short carrier pulse.
- A level calibration point can carry `date` (ISO) and `temperature` (°C) of its measurement.
- `start_tx(at=)`: a USRP's transmit stream starts at a time of its clock (`caps.timed_tx`), as `start_rx(at=)` does.
  `measure_tx_rx_latency()` transmits a burst into the receiver (a cable and attenuator) and measures the time from one to
  the other, kept in `caps.tx_rx_latency` (seconds; `caps.tx_rx_latency_measured`).
- A simulated radio in a realtime air has `caps.timed_start` and, with `transmit=True`, `caps.timed_tx`, so a timed
  transmit and receive runs with no radio: a burst started at T comes back at T plus the air's `latency` and `delay`, to
  the sample, every shot. One sim in an air hears itself, so `measure_tx_rx_latency()` measures the air's delay.
- `RxMeta.overload` (a DDC's input at full scale) reaches a server's clients too, a few times a second.
- `set_rx_gain_mode("track" or "track-clip", seconds=, headroom_db=)`: how long each look of a search is, and how far below
  the gain found to stay.
- `capabilities()` of a radio not open lists the radio's own gain control, `"agc"` (RTL-SDR, B2xx, bladeRF).
- `get_rx_freq_range(channel)` and `get_tx_freq_range(channel)`: the frequencies over the air the setters accept now,
  through converters, antenna ports and an offset.
- `err.InvalidValue` is a `ValueError` too.
- `caps.full_duplex`, and `caps.max_rate(channels)`: the highest rate to count on (a B210 with two channels carries
  half; an RTL-SDR drops samples above 2.56 MS/s). Choosing a radio by `need={"rate": ...}` counts by it.
- `caps.gain_follows_freq`: the receive gain ranges depend on the frequency, and `caps` has the ones where the radio is
  tuned (bladeRF, RX-888), so a gain fraction spans what the radio can do there.
- `initialize` returns channel 0's `get_rx_context()`: what the radio was put to.
- `get_rx_antenna`/`get_tx_antenna` and `get_rx_bandwidth`/`get_tx_bandwidth` answer before anything is set, where the
  radio can say (USRP; the bladeRF's filter).
- `sensors()`, `get_time()` and `set_time()` on every device (`caps.hardware_time`: USRP, the simulator).
- `start_rx(at=)` starts receiving at a time on the radio's clock (`caps.timed_start`: USRP, the simulator). Radios
  sharing a clock and PPS receive the same instants. A USRP can't cancel one: after an early `stop_rx` the next stream
  waits for that time.

Antennas, the simulator and the air:

- `Sim(tx_queue=seconds)` transmits as a radio does: `write` fills a queue that is sent at the transmit rate, and
  stopping or closing without draining drops what hasn't gone.
- An antenna can have a `tx_optimal`, the ranges transmit chains use in place of its `optimal` (frontends files and
  `base.antennas.Antenna`).
- An `Air` has a link: `delay` and `delay_rate`, `doppler` and `doppler_rate` (phase-continuous), `phase`, and `noise`
  (with a `seed`), set at any time and heard by every receiver of it. `poll` and `lead` make an air as little as a
  millisecond late (`Air(latency=0.001, poll=0.001, lead=0.001)` with sims of matching `block_samples`), and a transmit
  channel in the receiver's own process is seen at once.
- `Air(channel=factory)`: each transmitter and receiver pair gets its own channel function, `fn(samples, first, rate)`,
  with its own state (fading, multipath, a filter).
- A `Sim` has `ref_ppm` (its LO and sample clock together), `phase_noise` (a free-running oscillator's 1/f^2 skirt), and
  on transmit `tx_iq` (I/Q imbalance) and `tx_lo_leak`; `set_reference` changes the first two.
- A `Sim` has a `position` and `velocity` (`set_position`): the air delays what passes between two radios by their
  distance, stretches time and shifts the carrier by their range rate (the Doppler), and with `Air(path_loss=True)`
  loses it to free space.
- `pysdrlib air NAME`: the air in a process of its own, mixing once for wall-clock receivers, off their GIL and CPU.
  `Air(process=)` chooses; without one, receivers mix for themselves.

Running a server and transmitting:

- `pysdrlib server --install-service` works on Windows: a scheduled task that starts at boot with nobody logged in, and
  starts the server again if it stops (the server guide).
- `pysdrlib server --log-file FILE` logs to a file.
- `docker/`: a `Dockerfile` and `compose.yaml` that run a server in Docker from the release, and `Dockerfile.source` with
  `compose.source.yaml` for one built from the checkout (the Docker guide).
- `stop_tx(drain=True)` waits until everything written has been transmitted, then stops, on a local radio and over a
  server. Without it `stop_tx` and `close` stop at once and drop what is still queued, as before: a program that writes a
  burst and stops right away has to ask. `pysdrlib client ... transmit` does.

### Security

- Another user of a machine could make a server (or any receiver of an `Air`) run their code, by creating the shared
  memory directory first: an air process is now believed only from a private directory, and talks JSON, not pickle.
- The server's main socket limits the size of a request. One bad transmit token no longer stops a device transmitting,
  and a flood of subscriptions no longer stops its stream.
- A full `/dev/shm` no longer crashes the process that writes a ring there: clients use the socket.
- Control characters are removed from what a server, or its announcement, says before it is printed.
- Anyone who can reach a server can still switch on a bias-T, and with `--allow-tx` transmit: `pysdrlib.remote`,
  Security.
- The service `--install-service` writes may use half the machine's (or container's) memory (`--memory-max` to say
  otherwise).
- A transmitting `Sim` keeps only the latest samples written, so a server's client can't fill its memory with them.

### Changed

- `find_gain`, `snr_gains`, `sweep` and `record` are made of small helpers (`find_gain`'s search and the SNR search are
  classes of phases), with the same results; `best_split` is given the clip check as an argument rather than reading an
  attribute of `look`.
- A read is about 2 us cheaper: `RxMeta` is copied by its fields, not `dataclasses.replace`.
- The bladeRF and UHD extensions bind each receive/transmit pair of controls from one declaration (`hw::def_dirs`).
- An RTL-SDR changes gain and gets fresh samples in about half the time (its USB transfers are about 5 ms, not 55 ms
  at 2.4 MS/s, and a gain change sends half as much): a gain search there takes about 2 s, not 3 to 6.
- An RTL-SDR retunes in about 48 ms (was 66) and a sweep step takes 61 ms (was 90): its USB control transfers are about 4 ms
  each, so fewer is faster. The tuner's I2C repeater stays on while streaming (a patch of the vendored librtlsdr: each
  turn on or off cost two transfers, and every tuner call made one of each), and the transfer that takes the control
  endpoint's stall after it was idle is skipped when it was just used.
- An RX-888 stops in 4 ms (was about 490) and changes its sample rate in 24 (was 420): its statistics thread slept half a
  second at a time, and stopping waited for it (a patch of the vendored core).
- In a source checkout `pysdrlib build` also compiles pysdrlib's own extensions in place, those whose sources changed.
- The air's mixing, and the simulated radios' noise, tones and receiver flaws, are C++ with the GIL released, vectorized
  (AVX2, AVX-512: the CPU picks, and `PYSDRLIB_SIMD` caps it), all giving the same bits for any block size: about 5x
  faster per transmitter and receiver pair for the mixing, 5-40x for the noise and tones.
- `PYSDRLIB_HW=1 pytest` no longer transmits: the hardware tests that do are marked `transmit` and also need
  `PYSDRLIB_TX=1`.
- The software DDC (`set_rx_lo_offset`, offsets, notched taps, rates the hardware can't make) takes less than half the
  CPU on x86-64 with AVX2, and the RX-888's, whose input is real, about 40% less.
- Faster: `File` reading cf32, cu8, cu16, cf16 and the other complex formats (4x and more), playing a recording with
  many captures, receive notches (about 2x), and gain mode `"track"`, which lost samples from 10 MS/s up.
- `sweep(gain=)` sets the gain after the first retune.
- Newer bundled libraries: UHD 4.10.0.0 (was 4.9.0.0, and fixes a rounding bug when a B2xx tunes its RF PLL), libbladeRF
  from bladeRF 2025.10 (was 2024.05) and libhackrf from HackRF 2026.01.3 (was a commit from late 2025).

### Fixed

- A B2xx puts nothing on the air until `start_tx`: UHD ran the AD9361's TX quadrature calibration, which sends a tone
  through the transmitter (a short carrier pulse, two 11 ms apart, at the tuned frequency, well above a minimum-gain
  transmission), when the radio was opened or the transmitter first tuned (`initialize` did, for a program that only
  receives) and each time a transmit stream started. A patch of the vendored UHD (`tools/vendor/uhd/patches`) never runs
  it, so the transmitter's I/Q balance keeps the chip's reset values (a tone's image 36 dBc below it, 49 dBc after) until
  `calibrate_tx()` (below) runs; `PYSDRLIB_UHD_TX_CAL=auto` brings UHD's own calibration back. The transmitter is also tuned when `start_tx` starts the stream (`get_tx_freq` says the frequency
  asked for meanwhile).

- RTL-SDR: on a host where the first USB write while streaming stalls, a change of sample rate (or of LO offset) could
  leave the tuner's narrow filter of the old rate on, without an error: what was away from the centre was cut off.
- After a flushed retune or gain change through the software DDC, the samples in transit were skipped at the stream's
  rate, not the hardware's: a HackRF read at 48 kS/s waited 2.75 s (now 0.15 s). A read of a few samples after a flush
  skipped them a few at a time.
- `find_gain` and gain mode `"track"` through the software DDC (or on an RX-888) counted overload from samples still at
  the gain before, and could settle tens of dB low (a HackRF with `set_rx_lo_offset`: 54 dB where 92 was right).
  `RxMeta.overload` after a flushed change counted them too.
- Gain modes `"track"` and `"track-clip"` didn't see a converter overloaded through the software DDC (or on an RX-888) by
  a signal outside the band: the gain stayed where it was.
- The help of the `gain` and `gain_mode` controls (`pysdrlib.controls`) names `track-clip`.
- `find_gain(goal="snr")` on a radio with several gain stages often kept the radio's own split without comparing the
  others, and judged them by their nominal gain: a HackRF's amplifier stayed off where it was worth 10 dB of SNR.
- `find_gain(goal="snr")` took frequent bursts for the noise floor and set far too little gain (20 dB where 66 was
  right, 39 dB of their SNR lost), and gain tracking took them for a floor that moved, searching again and again.
  So did bursts longer than a look (the search now reads again with looks of 0.25 s, at most 4 Mi samples, which takes
  seconds), and bursts with gaps of 16 us at 20 MS/s. (A search that happens to run wholly inside one long burst still
  takes it for a signal that is always there: about 1 start in 12 with 200 ms bursts every 300 ms.)
  A front end near its limit, whose floor rises by more than the gain, no longer sets it off (a B210 at 98 MHz: 4 s).
- `find_gain`, gain `"auto"`/`"auto-clip"` and tracking passed a gain as clean while a short strong burst in a long look
  clipped: 8 clipped samples within 64 now count, whatever share of the look they are.
- Gain tracking returned to a gain that had just clipped when its search missed the burst, over and over; it now stays
  6 dB below it until a retune or a floor move. And it looked for clipping only in the last 65,536 samples of a read.
- Gain tracking didn't search again after a retune with `flush=True`.
- A `read` of several channels reported only the overload of its first 20 ms (`RxMeta.overload`).
- A server that could not start (its port taken, say) could hang the program later, in Python's garbage collector.
- A HackRF whose sample rate was changed straight after `start_rx` stalled, or delivered a fifth of the rate, until
  stopped and started again.
- A gain `find_gain` or gain mode `"track"` changed while receiving is a `"gain"` event in `RxMeta.events` (none was),
  and `read_into` drives `"track"` as `read` does.
- On Windows a server took a HackRF (or RTL-SDR) it was using for another, free radio, and the one it had for
  unplugged: a second client got `NoDevice` instead of the radio it asked for or `Busy`.
- A USRP B210 cut the first 8 ms off anything sent after `start_tx`, or after its transmitter ran dry: the driver now
  sends 12 ms of silence ahead.
- `set_rx_offset` on a radio with two receive channels moved the reported frequency twice (B210, bladeRF 2.0).
- An RTL-SDR no longer drops samples at its lowest rates (250 kS/s and below): the queue holds two of its transfers.
- A driver's own library errors are `pysdrlib.err.Error`s, and a closed device's are `err.NotOpen` (a HackRF's was
  `INVALID_PARAM`, now `NOT_OPEN`): they can be caught without knowing the radio.
- `find_gain` on an RX-888 no longer warns that its own gain steps are out of range.
- Leaving a `with` block after closing the device in it no longer raises `err.NotOpen` (which replaced the block's own
  exception).
- A sample rate of 0 or less raises `err.InvalidValue` (a receive rate was clamped to the radio's lowest).
- HackRF, RTL-SDR and RX-888 controls called while another thread closes the device no longer use freed memory.
- NaN and infinite frequencies, rates, gains, bandwidths, corrections and times raise `err.InvalidValue` (a NaN rate
  wedged the RX-888's stream).
- A rate or correction change before a timed start no longer raises `StreamStalled`. A USRP B2xx change that would
  restart the stream before the start is due raises `err.Busy`.
- With `set_rx_offset`, a frequency is accepted by where the radio has to tune, and `set_freq_correction` no longer moves
  the stream at an end of the range. A refused retune no longer leaves the radio on another antenna port.
- `pysdrlib record` no longer loses the last partial block when a stream ends or stalls, `-t` holds at low rates, and a
  file that fails to close no longer leaves the radio receiving.
- Writing raw samples over a recording removes its stale `.sigmf-meta`, which made `File` decode them wrongly.
- The simulated radio works at low sample rates, and again after `disconnect`, close and reopen.
- Receivers of an air process hear again after `stop_rx`/`start_rx`, accept settings from other threads, and carry on if
  the process stops.
- `open_tap` of a busy radio says `Busy` instead of stalling the server, and one bad server no longer breaks
  `open("*/")`.
- `pysdrlib air`, `bench`, `play` and `record` report ordinary mistakes without a traceback.
- Crashes in the extensions on a corrupt shared memory ring, absurd queue sizes and one DDC used from several threads.
- A tcpiq or udpiq port outside 0-65535 raises `err.InvalidValue`.
- `options.apply_settings` raises `ValueError` for a value the radio refuses.
- An RTL-SDR Blog V4 or V4L tunes HF (from 500 kHz): it was held to 24 MHz.
- The RX-888's gain fraction spanned both inputs' ranges at once (on HF everything above 0.6 was the same gain), and a
  bladeRF's reported gain could be one the radio had clamped.
- `open("host/")` on a server with nothing attached falls back to the one type it offers with no radio (`openable`), not
  to the one type it was given: a server of `sim` and `hackrf` now opens the `sim`.
- `discover` listed every driver a server could name as "openable", attached or not ("a new bladerf" on a host with
  none). A server now says which of its types open with no radio (`Server.openable`: `sim`, and what it was told to
  serve), and `discover` and
  `client list` offer only those unless a unit is attached.
- A call to a server whose connection was lost (it restarted while the client ran) no longer blocks forever in the send:
  it raises `TimeoutError` within the call's timeout, as a missing reply does.

## 0.9.2 (2026-12-09)

### Upgrading a deployment

- Rebuild an extension built before this release (`pysdrlib build`): without the new calls, `find_gain` judges
  clipping by the DDC's output as before, and the controls below raise `AttributeError`.

### Added

Controls the software DDC gives (see the receiving guide):

- `set_rx_offset` (`get_rx_offset`, `get_rx_offset_range`) centres the stream above or below the frequency the radio is
  tuned to, at once, with no retune and no gap. `get_rx_freq` and `RxMeta` follow, and `set_rx_freq` still puts the
  stream's centre where it is asked, tuning the radio to `f - offset`.
- `open_rx_tap(offset, rate)`: another receive channel from the same radio, a DDC of its own into a queue of its own
  (`RxTap`: `read`, `offset`, `freq`, `stats`), such as an FM band and an airband channel from one RTL-SDR. Over a server
  too: the tap is hosted as a device of its own (`Op.OPEN_TAP`), so any number of clients read it, over the socket or
  shared memory, and it goes with its client or its radio. For radios with the software DDC.
- `add_rx_notch(freq, width)` (`remove_rx_notch`, `get_rx_notches`) takes a strong signal at a known frequency out of
  the stream before anything decimates it, and it stays put over the air when the radio retunes. `set_rx_digital_gain(db)`
  is a gain in software after the radio, in float; a level calibration is for the one it was made at.
- `ddc_bandwidth` (the share of the rate out that is passband: 0.5 to 0.92, default 0.8) and `ddc_rejection` (how far
  down the stopband is: 40 to 140 dB, default 100) shape the filter, and `Ddc` takes `pass_` and `atten_db`. A wider
  passband is a sharper filter, a shallower stopband a shorter one. What lies beyond the output's edge never aliases in,
  to the depth chosen.
- `RxMeta.overload`: with a software DDC (and on the RX-888), the share of the converter's samples at full scale since
  the previous read, which the DDC's output can't show. A stream logs a warning once when it passes 0.1%
  (`settings.native.OVERLOAD_WARN`).
- `ddc` is a setting (`set_setting("ddc", False)`, in `caps.settings`) for any radio with a DDC, and
  `open("host/driver", ddc=False)` opens a radio on a server without it. It was a `TypeError`.

### Fixed

- A tap that stopped fitting the radio's rate (a rate change left no room for it) never came back: it is made again at a
  rate that fits it, and over a server stays hosted meanwhile, where its client got `Lost`. `ddc_bandwidth` and
  `ddc_rejection` reach taps of a radio the hardware makes the rate of. On a remote device `ddc`, `ddc_bandwidth` and
  `ddc_rejection` assigned to were set on the client only: they set the radio's settings now. A remote tap's `offset`
  beyond what fits raises as a local one does, `strict` errors don't say the value was clamped, and a tap that went with
  its radio isn't warned about at close. An offset, notch or tap that isn't a finite number is refused (a NaN offset
  poisoned the radio's frequency), and a simulated radio's taps end when it closes.
- `find_gain` through a software DDC (and on the RX-888) judged clipping by the DDC's output, which hides what overloads
  the converter: a strong signal outside the band it keeps (an AM broadcast station on HF) clipped the ADC, and the
  search went on to the radio's most gain, with the distortion landing in the band. It counts the input's samples at
  full scale too, and stops at the gain where they clip, as it does at a rate the hardware makes.
- A UHD radio (B210, X3xx) at a receive rate made by the DDC reported the hardware's rate (`get_rx_sample_rate` 220,690
  for 44,100) after `initialize` or a two-channel `start_rx` moved its master clock, and pinning `master_clock_rate`
  dropped the DDC. The rate stays, and the DDC follows the clock.
- `initialize(rate=...)` at a DDC rate below a UHD radio's lowest transmit rate warned about the transmit rate. The
  transmitter runs at its lowest, as it has no DDC.

## 0.9.1 (2026-12-08)

### Upgrading a deployment

- An extension built before this release (an out-of-tree driver, or an old in-place build) lacks `set_rx_ddc`: rebuild
  it (`pysdrlib build`), or `AttributeError` is raised on the first rate change.

### Breaking

- The radio's own gain control is the gain mode `"agc"` (was `"auto"`): `set_rx_gain("auto")` is pysdrlib measuring a
  gain once, on any radio, and the two are no longer spelled alike.
- RX-888: samples are full scale at 1 on every model (a full-scale ADC tone comes out at amplitude 1), where they
  depended on the model and the rate before. Rescale any level thresholds set for it.

### Changed

- RX-888: pysdrlib converts the ADC's samples to I/Q itself, with a DDC of its own on pffft, in place of ExtIO_sddc's.
  It makes any rate from 10 kHz to 32 MHz, not only the eight it had, and tunes to within a hertz or two. FFTW is no
  longer needed to build it or bundled, and its library is a fraction of the size (no per-CPU builds).

### Added

- Every native radio receives at rates its hardware doesn't make, below its lowest (down to 1 kS/s) and between its
  discrete rates: it runs at a whole multiple, and pysdrlib's DDC filters and decimates (80% of the rate flat, 100 dB
  down beyond). Indices, gaps and timestamps are the stream's at the rate set, and the log says `software DDC from
  20 MHz to 100 kHz`. `caps.rx_rates` lists the receive rates where they differ from `caps.rates` (still the hardware's,
  and what transmit uses). `open(ddc=False)`, or `sdr.ddc = False`, turns it off: such a rate is then clamped to the
  hardware's, with a warning, as before.
- `pysdrlib.base.lib._samples.Ddc`: the DDC on its own, for real or complex samples at any rate in and out.
- `choose` (`need`/`want`, and a server's) counts the receive rates a DDC makes.

## 0.9.0 (2026-12-08)

### Upgrading a deployment

- Upgrade servers, relays and clients together: the remote protocol is 7, and doesn't talk to 0.8.
- A server's device sockets now bind fixed ports, the lowest free from 10 above the bind port (5565-5660 for 5555):
  open those in a firewall, or give `--port-range any` for any free port as before.
- Service files and scripts: `pysdrlib record`/`client rx` `--rx-gain` is `--gain`, `pysdrlib play --fmt` is
  `-f/--format`, and format names lose their `t` (`ci16t` is `ci16`, `cui8` is `cu8`).
- A frontends entry matched on a USRP's or bladeRF's label with its serial in it needs `serial` instead. A port that
  had no chain of its own took another's: give each port in use its own (a radio now picks its port by frequency from
  them, see Added).
- Recordings get a metadata file beside them by default (`--no-sigmf`, `sigmf=False` for the samples alone).

### Breaking

- The radio's own gain control is the gain mode `"agc"` (was `"auto"`): `set_rx_gain("auto")` is pysdrlib measuring a
  gain once, on any radio, and the two are no longer spelled alike.
- The remote protocol is version 7: a server and its clients must both be this release (the version check says so).
- `Formats` names are the common ones, as SigMF and file extensions have them: `ci16`, `ci8`, `cu8`, `i16`, `u8`...
  (were `ci16t`, `ci8t`, `cui8`, `i16t`, `ui8`). The old names are gone from `Formats` and `sample_format`, so a
  stream's format and a file's are named alike; a file named by an old one (`.ci16t`, `.cui8`) still reads.
- A recording always has its metadata: `FileSink` (and so `record`, `PreRoll`, a replay's transmit file) writes SigMF
  unless `sigmf=False` (`pysdrlib record --no-sigmf`). A name with no extension (`cap`) is a SigMF recording, as
  `cap.sigmf` is; one with another extension (`cap.cu8`) keeps the samples there, as other programs expect them, with
  `cap.cu8.sigmf-meta` beside it naming them (`core:dataset`), which `File` reads back. A format SigMF has no name for,
  and appending, write the samples alone. `pysdrlib record --sigmf` is the default now.
- `pysdrlib record --rx-gain` is now `--gain` (and `pysdrlib client rx`'s), as programs on pysdrlib name it.
- `pysdrlib play --fmt` is now `-f/--format`, as in `pysdrlib record`.
- A USRP's and a bladeRF's label no longer repeats its serial (`DeviceInfo.serial` has it). A frontends entry matched
  on a label with the serial in it needs `serial` instead.
- A port with no chain of its own (nor one for any port) has nothing between it and the air: it no longer takes
  another port's chain (an LNB's LO, a converter's) when it is selected.
- `targets.parse_tcpiq` is now `targets.parse_stream`, which returns the driver too (`("tcpiq", {...})`), and
  `targets.is_stream` says whether a string is a stream URL (`tcpiq://`, `udpiq://`).
- `options.open_device` raises instead of exiting: `ValueError` for options that don't go together, and what
  `pysdrlib.open` raises, so a program with a window can use it. `pysdrlib record` still exits saying why.
- A bool device setting given as text takes on/off, true/false, yes/no or 1/0 (`"off"` was True); other text is
  `err.InvalidValue`.
- `pysdrlib client ADDRESS list` is one table of the server's radios: each with its serial, its name (the frontends
  file's description), and "free" or who has it and where it is tuned. The list of drivers is gone from it and from
  `pysdrlib ls`: only radios that are there can be opened.

### Changed

- A command given no radio (`options`) opens `$PYSDRLIB_RADIO`, else the first radio attached, rather than refusing;
  `pysdrlib.open()` takes `$PYSDRLIB_RADIO` too.
- `"radiohost/"` (a server, no radio named) opens what the server picks, rather than asking for a radio; a server with
  nothing attached that can open only one type (`pysdrlib server --devices sim`) opens that.
- `pysdrlib._info` and `pysdrlib._bench` are public: `pysdrlib.info` (`info()`, `todo()`, `text()`, `cpu()`) and
  `pysdrlib.bench` (`formats(names=)`, `storage`, `recording`), for a program's own report.
- A SigMF recording written from `RxMeta`s is dated by when its first sample was received, not when the file opened
  (where the radio's clock holds no date).
- A controller whose lease runs out no longer stops receiving: transmitting stops, the stream goes on for whoever
  listens, and the controller has the radio back without asking if it is heard from within two minutes
  (`settings.server.RECLAIM_GRACE`) and nobody claimed it. After that, with nobody listening, receiving stops.
- `pysdrlib server` binds the device sockets to fixed ports: the lowest free from 10 above the bind port (5565-5660
  for 5555; 5556-5564 stay free for a relay),
  so a firewall rule or an SSH tunnel can be written ahead. `--port-range any` takes any free port, as before.
- A server, client or relay takes a server as `host`, `host:port` or an endpoint everywhere (`Client`, `RemoteDevice`,
  `pysdrlib client`/`relay`), and `pysdrlib client` with no server asks this machine's (or the one in
  `PYSDRLIB_SERVERS`). A server that doesn't answer is told apart: nothing listening, unreachable, or not a pysdrlib
  server.
- A client warns once when heartbeats fail, and says when the server answers again.
- A stale vendor library's warning names one fix, `pysdrlib build --all`, and no longer its cache path.
- `pysdrlib` with no command prints its help and succeeds; `pysdrlib --version` says the version.
- `pysdrlib udev --install` run as a user runs itself again through sudo (with this Python, so a virtual environment's
  install works), rather than failing to write the rules.
- Opening a USB radio that isn't there (`NoDevice`) says why where it can tell: the unit on USB that didn't answer and
  the reason (no udev rule, open in another program, stuck), a library not built, or `pysdrlib ls`.
- `pysdrlib record` says what it writes before it starts (format, bytes a second, when it stops), and notes a format
  SigMF has no name for (the samples alone, no metadata). `pysdrlib ls` with no radio says what to try.
- UHD's own console log shows errors only by default (`UHD_LOG_CONSOLE_LEVEL`, `server --uhd-log`). Its warnings were
  about steps on the way; the driver warns of a rate it couldn't give, and logs an odd decimation (its filter rolls
  off towards the band's edges) once.
- A client waits up to 30 s for a server to open a radio, whatever its `timeout` (a USRP's first open loads its FPGA).
- Between releases the version is the next one's `.devN`; `require()` accepts such a version.
- Faster, by measurement on one machine (`tools/bench_*.py`):
  - `FileSink` writes ci8, cu8 and ci16 3-6 times as fast (763, 827, 566 MS/s), converting in C++; `File` reads
    integer formats in C++ too.
  - A small `read` (256 samples) takes about 7 us, not 24: a driver's thread converts a transfer into the queue with
    the queue's lock released, so a read no longer waits for it.
  - Sample conversion is built for any CPU and with AVX2, and runs the widest the CPU has on every platform: Windows
    and macOS wheels converted with plain loops before (2-3.5 times slower encoding on Windows). Packed 12-bit decodes
    with AVX2 too. `PYSDRLIB_SIMD=generic` runs the other build, which gives the same bits; `pysdrlib info` says which
    runs.
  - A remote client over the socket receives about 2.5 times as fast (about 500 MS/s, unpaced on one machine): blocks
    are decoded straight into the reader's buffer.
  - A cold `pysdrlib.open("sim")` takes about 100 ms, not 210: installed drivers' entry points are read only for a name
    pysdrlib doesn't ship.
- The benchmarks are `tools/bench_*.py` (overhead, kernels, read, files, remote, open), each with `--check` against a
  baseline in `.benchmarks/`; `tools/bench/` is gone.

### Added

- The `udpiq` driver: raw I/Q in UDP datagrams, received like a radio (`pysdrlib.open("udpiq://:5004")`, a
  multicast group as `udpiq://239.1.2.3:5004`), in any stream format (`sample_format=`). A sample split across datagrams
  is put back together. Python only, nothing to build; `pysdrlib record udpiq://:5004` records one.
- A radio picks its antenna port by frequency: where its chains (a frontends file, `set_chains`) say what is on each
  port, each `set_rx_freq`/`set_tx_freq` selects, on that channel, the port whose antenna is best there (one the radio
  can tune it through, then the antenna's `optimal` range nearest the band the rate spans). A switch while receiving is
  an "antenna" `Event`. A port selected by name stays selected until `set_rx_antenna("auto")`. `controls` has an
  `antenna` control (`auto` or a port) on a radio with several.
- `--antenna NAME[,NAME]` (`options.add_tuning_args`, `pysdrlib record`, `pysdrlib client rx`): the receive antenna
  port, kept whatever the frequency, one for every channel or one per channel in order (`auto`: by frequency, the
  default); `options.antennas_for` reads it.
- `options.request(args, name)` reads the radio options into a `Request` without opening it (`.open(need=, want=)`
  later); `add_device_args` takes several flags (`("-d", "--device")`) and a dict of values; `add_tuning_args` and
  `tune` are `--freq`, `--rate`, `--gain`, `--headroom` and `--set` for any command, and `check_tuning`,
  `apply_settings` go with them.
- `pysdrlib.controls`: a radio's receive controls built from its caps (gain, stages, gain mode, filter, reference
  error, clock, its own settings, DC correction), listed with their values and applied by key from text.
- `PreRoll(seconds)`: the last seconds of a stream held in memory with their `RxMeta`, written to a `FileSink` when
  something happens (`start(path, mark="trigger")`), or saved as they are (`write`).
- `Device.spectrum_inversion = True`: `read` conjugates the samples of a channel whose spectrum arrives mirrored
  (`get_rx_inverted`), and `get_rx_context` says they were put right (`undone`).
- `RxContext.freq_accuracy(freq)` (what a frequency read off the samples is worth, in Hz) and `level_dbm(dbfs)` (dBm,
  and whether at the antenna, its port or the radio's connector).
- `pysdrlib.open("*/", servers=[...])` chooses among the servers given rather than those announcing themselves.
- `targets.servers` takes a list, gives each server once, and says when an entry names a radio rather than a server.
- `Radio.describe()`: one line for a list or a picker; `pysdrlib ls --servers [SERVER ...]` lists what servers have,
  with the target of each.
- `find(quiet=True)` and `discover(quiet=True)` log what the vendor libraries print while looking (debug) instead of
  writing it to stderr; `devices.stderr_to_log()` does it around anything else.
- The tcpiq driver logs what happens to its connection: a sender connecting, dropping or taking over, the server
  closing the stream, an rtl_tcp header, the rate samples arrive at.
- `base.gain.CLIP_LEVEL` and `MAX_CLIP`: the clipping rule `find_gain` and `clip_fraction` use, for a program that
  judges samples alike.
- A client reports `python -m package command` and a command's subcommand as its program ("rpps rx"), not "__main__".

- `Device.read` and `read_into` are typed by `meta` and `channel` (overloads): a type checker knows `read(n, meta=True)`
  gives `(ndarray of complex64, RxMeta)`, and `read(n, channel=(0, 1), meta=True)` a list of `RxMeta`.
  `pysdrlib.tcpiq` declares `__all__` (`FORMATS` is public).
- A remote client may receive in a wire format of its own, a viewer too: `RemoteDevice(rx_wire="ci8")`,
  `set_rx_wire()`. The server encodes each format in use once; `metrics()` counts the subscribers of each (`profiles`).
- `pysdrlib server --lan`: serve the network (bind every interface) and announce the server on it.
- `pysdrlib server --config FILE`: the options from a TOML file; and `--install-service [--user]`: a systemd unit that
  runs the server with the options given (`pysdrlib.remote.service`).
- `RemoteDevice(reconnect=True)` (`pysdrlib.open("host/hackrf", reconnect=True)`): a server lost is reconnected to,
  the settings made are made again and receiving starts again; the read goes on, with an Event "reconnect".
- `pysdrlib info` (`--json`): the version and install, extensions, each driver's library, udev rules, images, radios
  and those on USB that didn't answer, optional packages and `PYSDRLIB_*` variables, ending with what to do and the
  command for each. `pysdrlib build` runs it after building.
- `pysdrlib bench`: each sample format into and out of complex64, the drive's speed, and the fastest rate `record` keeps
  up with in each format there.
- `pysdrlib completion bash|zsh`: a completion script for the commands, their options and the drivers.
- `pysdrlib reset TARGET` (Linux): a USB reset of a stuck radio, as if unplugged and plugged in again
  (`devices.reset_usb`). It refuses one a program has open, unless `--force`. A stuck radio in `ls` names it.
- `pysdrlib ls` and `client list` show a radio that is on the USB bus but that no driver answered for (Linux), and
  why: its library isn't built, no udev rule, it is open in another program (named, where this user can see it), or
  it is stuck (a B210 after a program streaming from it died). `devices.unanswered()`; the server logs one when it appears.
- `find_gain(goal="snr")` (and `set_rx_gain("auto-snr")`, `--rx-gain auto-snr`, `sweep(gain="auto-snr")`): the least
  gain with the best SNR, under the one that clips. It measures the noise floor across gains and stops where the
  front end's noise takes over, then steps down while distortion grows faster than the gain. More gain past that
  point buys no SNR, only intermodulation spurs, compression and LO leakage. `find_gain(report=True)` returns a
  `GainReport`: the knee, the floors it measured, the SNR given up, any distortion, and how far DC stands over the floor.
  Where strong signals are present, their own SNR checks the knee (a busy band raises the floor it is fitted to). On
  a radio with several stages (HackRF), the split of the gain with the least noise is chosen. It steps down out of
  compression too (a compressing front end never clips), and reports the radio's own spurs (`spurs_hz`) and the
  compression it measured (`compression_db`). Tried on a B210, a HackRF and an RTL-SDR: on the HackRF it set 18-20
  dB less gain than goal="clip" for the same SNR, and on an LTE cell's PSS, measured with RPPS, the B210 and the
  RTL-SDR kept their SNR within 0.6 dB with 25-35 dB (B210) and 7-18 dB (RTL-SDR) less gain.
- `find_gain(near=)`: start the search from a gain, widening until the one that clips is bracketed. `sweep(gain="auto")`
  passes the last step's gain, so a step whose gain hasn't moved takes two or three reads.
- A USB radio's link, on Linux: `caps.info["usb_speed"]` (the speed the port and the radio agreed on: "high" for USB
  2.0, "super" for USB 3) and `caps.info["usb_max_rate"]` (the most it carries of one channel), and a warning
  (`warn.SlowLink`) when a sample rate is set that the link can't carry: a B210 in a USB 2 port above about 10 MS/s,
  an RX-888 in one at any rate.
- `set_rx_gain_mode("track")` and `("track-snr")`: `find_gain` searched again between reads when receiving starts, the
  channel is retuned, a read clips, or the noise floor moves and stays moved. A slow AGC for every receiver with gain
  stages, run on the client over a server.
- The sim has a receiver's flaws for such tests: `adc_noise`, `dc`, `lo_leak`, `oip3`, `p1db` (a front end
  compressing) and `spurs`.

### Fixed

- The sample conversion's generic build is built for plain x86-64 (`-march=x86-64`): a compiler that targets more by
  default (a distribution's x86-64-v3) built AVX2 into it, so it would not run on a CPU without AVX2, and
  `PYSDRLIB_SIMD=generic` ran AVX2.
- What only reports builds nothing, `PYSDRLIB_BUILD=auto` or not: `pysdrlib info`, and the radios that didn't answer
  (`unanswered`, `why_none`). A radio whose driver's library isn't built is still explained, by its package's USB IDs.
  A vendor library's build writes on stderr, never stdout (it went into `pysdrlib info --json`).
- A radio with no gain modes of its own (sim, RX-888...) takes back the mode it reports: `set_rx_gain_mode("manual")`
  raised `NotSupported`, so a program that saved its controls and set them again failed. Only a change of the radio's
  own mode reaches its driver.
- `err.Lost.samples` are corrected as `read`'s own are (`dc_correction`, `spectrum_inversion`): they were handed over
  as the radio gave them.
- A server given `--port-range` skips a port Windows refuses (`EACCES`: reserved, as Hyper-V reserves ranges, or held
  by another program) as it skips one in use; it stopped at it. And a radio whose sockets can't be bound no longer
  leaves the server unable to stop: their sockets are closed (one left open hung `Server.stop` for ever).
- On Windows, a client of a server on its own machine that isn't running is told nothing listens there, not "a
  firewall, or the wrong address": Windows tries a refused connection again for longer than the probe waits.
- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- `Formats.from_extension` (and so `File`, `FileSink` and `pysdrlib record`) recognises a format's own name as an
  extension: `.ci8t`, `.ci16t`, `.cui8`, `.f32`...

## 0.8.0 (2026-12-05)

### Upgrading a deployment

- Upgrade servers, relays, clients and shared-memory publishers together. The remote protocol is 6 and the
  shared-memory stream format is 2, and neither talks to an older version.
- A USRP B2xx on a server is now a `b210`: its ids are `b210-0`, not `uhd-0`. Change what opens or attaches to an id
  (`"host/uhd-0"`) or compares a driver name with `"uhd"`. `"host/uhd"`, `--devices uhd` and `"driver": "uhd"` in a
  frontends file still work.
- Change wire format names in service files and programs (`--wire`, `--rx-wire`, `--tx-wire`, `wire=`, `tx_wire=`):
  `cf32` (was `complex64`, `float32`), `ci16` (`int16`), `ci12` (`int12`), `ci12p` (`int12p`), `ci8` (`int8`), `cu8`
  (`uint8`).
- A server with drivers from outside pysdrlib: their clients can pass nothing, not even a serial, and call none of the
  driver's own methods, until the driver's class lists them (see below) or the operator allows arguments with
  `--allow-arg`.

### Breaking

- The radio's own gain control is the gain mode `"agc"` (was `"auto"`): `set_rx_gain("auto")` is pysdrlib measuring a
  gain once, on any radio, and the two are no longer spelled alike.
Opening and naming radios:

- The B2xx driver is `b210` (was `uhd`), beside `x310` and `x410`. `uhd` is now the family name of all three:
  `open("uhd")`, `find("uhd")`, `"uhd@SERIAL"` and `"host/uhd"` give the model of the unit found (`open("uhd",
  addr=...)`: the radio at that address). `DeviceInfo.driver`, a server's types and device ids say the model,
  `devices.ls()` has no "uhd", `device("uhd")` and `capabilities("uhd")` raise `err.NoDevice` with none attached, and
  `pysdrlib.uhd.Device` is gone (use `pysdrlib.uhd.B210`). `pysdrlib build uhd`, `images` and the `UHD_*` variables are
  unchanged.
- One `pysdrlib.open` for local radios and servers; `pysdrlib.connect` is gone. `connect(addr, "sim")` is
  `open("addr/sim")`, `connect(addr, need=...)` is `open("addr/", need=...)`, and `connect()` over the network is
  `open("*/")`.
- `pysdrlib.remote.choose` moved to `pysdrlib.choose`.

The device API:

- Frequency and sample rate are `freq` and `rate` everywhere (were `cf` and `Fs`): `initialize(freq=, rate=)`,
  `set_rx_sample_rate(rate)`, `ShmStream(name, rate, freq)` and its `.rate`/`.freq`, the air's channels, and a server's
  device status. Positional order is unchanged.
- One gain value, accepted by `set_rx_gain`, `set_tx_gain`, `initialize` and `record`: a fraction, `units.dB(30)` or
  (to receive) `"auto"`. `initialize`'s `rx_gain_db`/`tx_gain_db` and `record`'s `gain_db` are gone: pass
  `units.dB(...)` as the gain. `set_rx_gain_db`/`set_tx_gain_db` set one stage only (`stage` is needed). `set_rx_gain`
  returns the gain in effect as it was asked for (a `units.dB` for a `units.dB`, else the fraction), and
  `units.parse_gain` returns a `units.dB` for decibels (was `("db", 30.0)`).
- `pysdrlib client tx --tx-gain` reads a gain as `--rx-gain` does: a fraction, or decibels written `30dB`. A bare number
  above 1, which meant dB, is refused.
- `Device.state` is read-only.
- A server's device's `close()` removes it from the server only if this client put it there (opened its type, not taken
  over one already hosted). Otherwise it releases and detaches, also after `claim()`.
- USRPs no longer claim a bias tee they don't have (`bias_t` in settings before opening).

Files:

- `File` and `FileSink` scale by default: samples are as a device's, full scale ±1. `scale=False` reads and writes them
  as stored, which was the default.
- `File.next(count, partial=)` is now `File.read(count, start=None)`: at the end of the file it returns what is left,
  then an empty array, instead of raising `err.Overflow`.

Moved and removed:

- Tuning constants moved to `settings.py` files, read as `settings.<module>.NAME`: `remote.server.LEASE` is
  `remote.settings.server.LEASE`, `targets.DEFAULT_PORT` is `pysdrlib.settings.targets.PORT`,
  `remote.client.DEFAULT_TIMEOUT` is `remote.settings.control.TIMEOUT`, `shm.MIN_CAPACITY` is
  `shm.settings.ring.MIN_CAPACITY`, and so on.
- `Client` is no longer in `pysdrlib.remote.client`: import it from `pysdrlib.remote` (it lives in `remote.control`).
- `err._Error`, the base of pysdrlib's exceptions, is `err.Error`. `pysdrlib.file.err` is gone: use `pysdrlib.err`.
- `pysdrlib.base.buffer` (`RotatingBuffer`) is gone, with no replacement. So are `logger.new`'s `ch` and `fh` arguments.
- `pysdrlib.file.record` and `pysdrlib.file.play` were the command line's code, now private: from a program use
  `pysdrlib.record`, and `pysdrlib.open("file", path=...)` to play a recording.
- `options.parse_setting` raises `ValueError` for what is not KEY=VALUE (it raised `SystemExit`).
- The HackRF extension's libhackrf-named aliases are gone: `set_amp_enable` is `set_rx_rf_gain`/`set_tx_rf_gain`,
  `set_lna_gain` is `set_rx_if_gain`, `set_vga_gain` is `set_rx_bb_gain`, `set_txvga_gain` is `set_tx_if_gain`, and the
  module-level `board_id_read`, `version_string_read`, `usb_api_version_read` and `board_partid_serialno_read` are the
  device object's methods of the same names.

Servers:

- A client may call only listed methods: the generic `Device` controls, the radio's stage gain setters and settings,
  and what the driver's class names in `Device.REMOTE_METHODS`.
- What a client may pass a driver's constructor and `open` is declared by the driver's class
  (`Device.CLIENT_INIT_ARGS`, `CLIENT_OPEN_ARGS`, not inherited). `remote.server.CLIENT_ARGS` is gone, and
  `Server.client_args` is a method.

Drivers of your own:

- Frequency and rate hooks take `rate`, not `Fs`. A driver no longer stores or reads `self._Fs` and `self._cf`: a sample
  rate hook *returns* the rate the hardware chose (None: as asked) and passes it to `self._rate_changed(rate)`; the
  current ones are `self._rx_rate` and `self._rx_freq` (read-only). A `_rate_changed` override takes `rate=None`. What
  else a driver records goes through `_record_tuning`, `_tuned_value`, `_assume`, `_record_gain_mode` and
  `_record_change` (see "Adding a driver").
- `_set_gain_stage` takes the direction as `"rx"`/`"tx"` (was `"RX"`/`"TX"`), and the `_initialize` hook is gone.
- A compiled extension's test hooks `_dispatch_rx` and `_skip_rx` are `dispatch_rx` and `skip_rx`.

Environment:

- Variables that switch something on share one rule: "1", "true", "yes", "on" or "auto". So `PYSDRLIB_IMAGES=1` now
  works, and `PYSDRLIB_NO_PLUGINS` set to anything else (such as "false") is off.

### Added

- A server's frontends file can set up each radio and describe it: `ppm`, `ppm_accuracy`, `clock_source`, `rx_antenna`,
  `tx_antenna`, `settings`, `level` (level calibrations measured beforehand), `bias_t`, `tx: false` (don't transmit),
  and `calibrated`, `notes`, `location`, `max_input_dbm` (`caps.station`). Chains take `gain_db`, `azimuth`,
  `elevation`, `height` and `notes`, and `RxContext.antenna_level_offset` gives levels at the antenna (SigMF extension
  1.4.0). `Device.disable_tx`, `set_level_table` and `set_station` do the same without a server.
- `pysdrlib frontends check FILE`, and a server warns of an entry that matches no radio.
- A frontends file can `include` others (`"include": ["antennas/*.json"]`), to keep antenna definitions apart.
- A frontends file's `description` names a radio (`caps.description`, `Device.set_description`): shown by `list` and
  matched by `label=`.
- `pysdrlib.options.add_record_command(sub)`: the whole of `pysdrlib record` as a subcommand of your own command.
- `pysdrlib ls`: the radios attached to this machine and the drivers, opening nothing and probing no network.
- `pysdrlib.open()` picks a radio attached here, and `label`, `need` and `want` work without a server.
- `pysdrlib.capabilities(name or target)`: what a radio can do, also a server's, without opening it.
- `record(channel=(0, 1))` writes a file per channel (cap-ch0.sigmf...), each with its lost samples; `pysdrlib record`
  and `client rx`/`watch` take `-c 0,1`.
- `FileSink.missing(count)` records missing samples without an `RxMeta`.
- `sweep(gain=)`, with "auto" finding the gain at each step, and `RxMeta.gain_db`.
- `find_gain(capture=n)` returns the gain and `n` samples received at it, stepping down if they clip.
- `stream(stop=event)` ends its loop when the event is set, and `stream(cut=True)` splits blocks where the frequency or
  rate changed.
- `set_rx_chain(channel, polarization="H")` (and `set_tx_chain`) sets fields of one chain.
- Every `Device` has `stats` (None where it keeps none), `stall_timeout`, `attached`, `wire`, `dropped_blocks` and
  `file`; for passing a stream on, `stream_start()`, `take_stream_changes()` and `stream_number`.
- At the top level: `Chain`, `SampleFormat`, `sample_format` (the raw converters), `clip_fraction(samples)` (the share
  clipping, by the rule `find_gain` goes by) and `require("0.8")`.
- `Formats.<name>.dtype`, and `units.parse_range("118M-174M")`.
- `--remote SERVER` in `pysdrlib.options` (and so `pysdrlib record`).
- `Client.listing()` returns a server's whole `list` reply.

### Changed

- A server's log says who each client is: its program and address (`pyspecan at 10.0.0.4`) on every open, attach, claim,
  `start_rx`, close, lease expiry and refusal, and each connection says its pysdrlib version. `-v` adds every request
  with its time, and requests over a second long are logged.
- A server gives a device the lowest free number in its id (`hackrf-0` again after it is closed and opened), not the next
  one up (`hackrf-12`). An id is held until the device has finished closing.
- `client list` and `client stats` show the address a controller is at (`list` has `client` beside `program`).
- A server refuses to open, attach to or claim a radio for a client that sends no `program` (its name). The client
  library sends the script's name when you give none (`program="..."` in `pysdrlib.open`, `--program` on the command
  line), and a relay sends "pysdrlib relay".
- `client list` and `discover --list` show attached radios in the same table as `pysdrlib ls`, and end with a
  `drivers:` line (was a `types:` line first) that shows a family once: `uhd (b210, x310, x410)`.
- `--label` and `--serial` choose a radio as `pysdrlib.open` does: with a driver, simulated radios too, those whose
  capabilities are known first, and the next one if one fails to open.
- A stream of a replayed file ends at the end of the recording, with a shorter last block, instead of raising
  `err.Timeout`.
- `pysdrlib udev`, `images`, `update` and `build` start without loading numpy or the drivers.
- `UHD_LOG_CONSOLE_LEVEL` is set only as libuhd loads, not on importing pysdrlib's build code. Variables pysdrlib sets
  itself (it, `UHD_IMAGES_DIR`, `BLADERF_SEARCH_DIR`) are marked (`PYSDRLIB_SET_<NAME>`), so a child process doesn't
  take them for yours.
- For contributors: the extensions' C++ moved from `src/pysdrlib/_native/` to `csrc/pysdrlib_native/` (outside the
  installed package), the RX-888 library's own fixes to `tools/vendor/extio/shim/`, and `scaffold --root` is now the
  checkout, not the package. `LIB.bundle` declares what a wheel needs of a driver (required by `tools/bundle.py` and
  `testing.check_package`), and `base.native.MultiChannelNativeDevice` and C++ `ThreadedDevice` hold what the UHD and
  bladeRF drivers share.

### Fixed

- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- A server's open argument allow lists name only what each driver's `open` takes (an `index=` it didn't take was a
  `TypeError`).
- A server's viewer may call the methods that only read, such as `sensors()` and `rx_antenna_info()`.
- `stream(cut=True)`: the times of pieces after a sample rate change within a block.
- Native radios size the transmit queue from the transmit rate, not the receive rate.
- Setting the same sample rate again no longer postpones the report of a stalled stream.
- USRPs: a rate change that fails is no longer applied by a later one, and a stream started after a failed resume no
  longer reports the time stopped as lost samples.
- A server refused a named `sim` asked for with `need=`, `want=` or `label=` ("no radio ... attached").
- A server refuses `find_gain`'s `capture` from a client, which would have had it read any number of samples with the
  radio locked. `RemoteDevice.find_gain(capture=)` reads them itself, as before.
- On a server's radio, `find_gain` (and `set_rx_gain("auto")`) of several channels returns channel numbers as keys, not
  strings, so recording several channels with `gain="auto"` works.
- With `dc_correction`, the last short block of a stream over a recording that ended has its DC offset removed too.
- HackRF no longer counts the silence it sends before the first `write` (524,288 samples on every `start_tx`) as
  underruns.
- USRP B2xx: changing the sample rate while two channels stream no longer ends the stream (UHD's
  ERROR_CODE_ALIGNMENT). The stream is started again around the change, as it already was around a master clock change,
  and what goes by meanwhile now shows as lost samples (`RxMeta.gaps`) instead of nowhere.
- USRP B2xx: `master_clock_rate` over 30.72 MHz while two channels stream is clamped with a warning (an error with
  `strict`) instead of raising a bare `ValueError` and leaving the stream dead. `start_rx` of two channels with such a
  clock pinned raises `err.InvalidValue`.
- USRP B2xx: a rate set while stopped is no longer limited by the channel count of the last stream; `start_rx` fits the
  clock (and, over 30.72 MS/s with two channels, the rate) to what it starts.
- USRP B2xx: returning `master_clock_rate` to automatic (0) goes back to the rate asked for, not the one the pinned
  clock rounded it to.
- A `read` of several channels longer than the receive queues (half a second) no longer loses samples: the channels are
  read in turn, a block at a time.
- A retune (or other change) right after `flush()` is reported in `RxMeta.events`.
- RX-888: changing the sample rate no longer warns that fewer samples were delivered than the rate requires.
- `pysdrlib record`: a Ctrl-C (or SIGTERM, SIGHUP) right as samples were first written no longer says "stopped before
  any samples" of a file that has them, and one during a write no longer leaves the counts (or the files of several
  channels) a block apart. `pysdrlib.record`'s KeyboardInterrupt now has the `Recording` so far as `.recording`.
- RX-888: what goes by while a sample rate change restarts the stream (a few tenths of a second) now shows as lost samples
  (`RxMeta.gaps`) instead of nowhere. Setting the rate it already has no longer restarts the stream.
- A server bound to every interface no longer announces a link-local (169.254...) address beside a routable one.
- A `find_gain` or a fraction of gain on one thread no longer silences another thread's rounding warnings.
- On servers: `err.Lost`, `Overflow`, `Underflow` and `UnknownFormat` reach the client as themselves; the client's
  frequency and rate stay channel 0's after setting another channel; a call waiting for a busy radio is refused if its
  client lost control meanwhile; `capabilities` of, or giving back, a stuck radio no longer holds up the server; a
  relay's `list` shows the far radio's chains and serial; `play --serve` marks the start of its stream.

## 0.7.3 (2026-12-05)

### Changed

- `pysdrlib record`, `client rx` and `client watch` run until Ctrl-C when no `-n`, `-t` or `--size` is given.
  SIGTERM and SIGHUP end a recording the same way, with its metadata written.
- `--rx-gain` refuses a fraction outside 0 to 1 when the command line is read.

### Added

- `pysdrlib record` takes a target ("server/<device>", "tcpiq://host:port", "<driver>@<serial>"). A device a server
  already hosts is recorded as set, changed only as the options say, and stays hosted.
- `pysdrlib.open` takes `tcpiq://host:port` and `tcpiq://:port`; `targets.is_target` and `targets.parse_tcpiq`.
- `pysdrlib.options`: the options that name a radio and open it (`add_device_args`, `open_device`, `parse_setting`).
- `units.parse_gain` reads a gain as `--rx-gain` takes it.

## 0.7.2 (2026-12-05)

### Changed

- `units.parse_size` (and `pysdrlib record --size`) refuses "Mb", "Gb"...: bits, which it read as bytes.
- `units.format` gives values below 1 with a unit an m, µ or n prefix: "12.5 ms", not "0.0125 s".

### Added

- `FileSink` and `record` take `description=`, saved as SigMF's `core:description`; `sigmf.Meta.description` reads it.
- `units.format` takes `precision=` (decimal places), `prefix=` (such as "M", for "3672.123 MHz"), `sign=` and
  `compact=` ("100M").
- `FileSink.annotate` takes `freq=(lower, upper)`, saved as SigMF's frequency edges.
- `FileSink(extra=...)` takes `core:` fields it doesn't write itself, such as `core:author`.
- `pysdrlib record`, `client rx` and `client watch` take `--description`.
- Complex unsigned 32-bit samples: `cui32` and `cui32_be` (SigMF `cu32`).
- The unit parsers read small prefixes when the unit follows ("500 mHz", "25 uHz"), so what `format` prints reads back.
- `units.parse_rate`: a data rate in bytes per second, from "MB/s", "MBps", "Mbps" (bits) or "MiB/s".
- `FileSink.is_open`. A sink made with `open=True` can be used in a `with` block without a warning.

## 0.7.1 (2026-12-04)

### Added

- The Windows wheels carry the RX-888 too, over WinUSB (bind it with Zadig) instead of Cypress's driver. It builds and
  loads, but has not been tried with a radio on Windows.

### Fixed

- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- A USRP already open in this process is refused (`err.Busy`). UHD handed it out again, so two owners, such as two
  clients of one server, changed each other's stream without knowing.
- `pysdrlib record`, `client rx` and `client watch` write the format the output's extension names (`.cs16`, `.cu8`...)
  when `-f` is not given. They wrote cf32 into it, which then read back as noise.
- SIGTERM and SIGHUP end a program that has a device open and other threads running (0.7.0 left it waiting for them).
- A server no longer gives a device it opens the id of one it relays, which orphaned the relay.
- Closing a remote device no longer logs "no longer the controller" when a heartbeat arrives during the close.

## 0.7.0 (2026-12-04)

### Changed

- Installing from source compiles the extensions in parallel.
- A server closes a radio a client opened once nobody has controlled or watched it for `--lease` seconds, also after
  `detach()`. Devices hosted with `--open` stay.
- Remote sessions are closed when the client's process ends. Opening a device also makes SIGTERM and SIGHUP (where the
  program has no handler of its own) raise `SystemExit`, so that local and remote devices are closed.
- `pysdrlib.shm.stream.stream_dir()` and `manifest_path()`, and `ShmStream.path` and `.directory`, are `pathlib.Path`s,
  not strings. `pysdrlib.scaffold.files()` is keyed by `Path`s too.
- `pysdrlib.uhd.images.download()` is gone: use `pysdrlib images uhd` (or `pysdrlib.images.fetch`).
- Linux wheels carry every vendor library, built with libusb, FFTW and Boost inside, so using a radio needs no compiler
  and no vendor package. The bundled copy is used even where the system has one: `PYSDRLIB_SYSTEM_LIBS=1` (or names,
  `uhd,hackrf`) loads the system's instead.
- The bundled and `pysdrlib build` UHD drives the USRP X300/X310 and X410 too, not only the B2xx, so they need no system
  UHD (their drivers are still experimental, untried on a radio). It is built for size except where samples pass, and
  building it from source now also needs Boost.Serialization.
- On the command line a value with a prefix or unit is now a number: `--set`, `--arg`, `--init` and `server --open`
  give `5G` as 5000000000. Names (`serial`, `name`, `path`, `host`, antennas...) stay text.

### Added

- Windows (x86_64) wheels have radios: HackRF, RTL-SDR, bladeRF and USRP (B2xx; X300/X310 over Ethernet, not PCIe; X410), with their libraries inside. The RX-888 is
  not ported. Only the HackRF's receive has been tried on a radio. A radio needs the WinUSB driver (Zadig).
- `pysdrlib udev` prints the udev rules USB radios need, and `sudo pysdrlib udev --install` writes them.
- `pysdrlib images` fetches the USRP B2xx and bladeRF images, hash-checked, with no vendor package: what the attached
  radios need, by name, all, or from files you have (`--from`). `PYSDRLIB_IMAGES=auto` lets opening a radio fetch them.
- `pysdrlib.units` parses and prints frequencies, counts, times, sizes and decibels (`parse_hz("433.92M")`,
  `parse_time("5min")`, `parse_size("2GB")`), usable as argparse types, and extensible (`Quantity`, `.extend`).
- The command line takes them: `--freq 433.92M --rate 250k -n 1M -t 5min`, and `--rx-gain 30dB` sets decibels.
- `--size` (`record`, `client rx` and `watch`) stops a recording at a file size.
- `record`, `client rx`, `watch` and `tx` show their progress on a terminal (`--status` / `--no-status`).
- `pysdrlib.record(sdr, path, ...)` records from Python, with the stops, auto gain and progress of the command;
  `pysdrlib.status.Status` is its progress line.
- `FileSink(extra=...)` and `FileSink.annotate` add a project's own SigMF metadata.
- `import pysdrlib` imports each part when first used, so `pysdrlib.units` and `pysdrlib.status` load without numpy.
- `pysdrlib record` records from a radio attached here, with the options of `pysdrlib client ADDRESS rx`.
- `--rx-gain auto` (`record` and `client rx`) sets the gain with `find_gain` before recording; `--headroom DB` backs off
  from what it finds.
- `FileSink(digital_gain=k)` stores a SigMF recording's samples multiplied by `k`, kept as `pysdrlib:gain` (SigMF extension
  1.3.0); `File(..., scale=True)` and replay divide it out.
- Closing a SigMF recording that was given no sample rate logs a warning.

### Fixed

- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- A server no longer keeps a radio busy after the client that opened it has gone (a later client got "Resource busy"),
  and a client asking for a radio nobody is using gets it.
- The RX-888 library builds on 64-bit ARM Linux.
- A B2xx's two-channel stream started after a sample rate change could fail with `ERROR_CODE_ALIGNMENT`.
- A vendor library that is there but won't load says why, instead of "not installed and has not been built".
- A UHD images directory without the B2xx firmware is no longer taken for a complete one.
- `client tx --tx-gain` takes decibels, as documented: it was passed on as a fraction of the range.
- `get_samples` takes `timeout` on every device, not only a server's, and a server's waits for samples: it returned
  early, empty, when something else arrived first.
- A server's `find_gain` is given longer than other calls, so it no longer times out at low sample rates.

## 0.6.3 (2026-12-01)

### Added

- Documentation: new guides on transmitting, running a server, troubleshooting, and the command line and
  environment variables.
- A guide to the frontends file, *Antennas and converters*: receive and transmit chains, with examples.
- Named ports: a frontends entry's `ports` (or `set_ports`) names a radio's connectors; chains refer to them, and
  `start_rx(ports=...)`, `start_tx(ports=...)`, `read(port=...)`, `rx_ports` and `tx_ports` use them, on a server's
  clients too.
- `set_rx_order` and a frontends entry's `rx_order` correct a radio whose streams of several channels come back in the
  wrong order
  (not on a bladeRF, which takes one order only).

### Fixed

- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- `set_bias_t` on a radio without a bias tee, and a driver's setter for a gain stage the unit lacks, raise
  `err.NotSupported`, not a bare `NotImplementedError`.
- A device closed and opened again is switched back to the antennas and stream channels it had selected, which it went
  on reporting without selecting them.
- USRPs and `shm` streams give `caps.info["serial"]` once open, as other drivers do. A server's frontends entry keyed on
  a USRP's serial is now applied when a client opens it by type (`connect(addr, "uhd")`), where it was silently skipped,
  and `get_rx_context().hw` names the unit.

## 0.6.2 (2026-11-30)

### Added

- `pysdrlib update` (also `python -m pysdrlib update`) installs the latest release with pip, keeping the `remote`
  extra, or says that this is the latest. A copy installed from source is left alone.

### Fixed

- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- Where USB hotplug events don't reach a program (an unprivileged container), a long-running one such as a server now
  follows radios that reconnect: a HackRF that was replugged or reset is listed with its serial and opens again (while
  another HackRF is open, not until it is closed), and the first open of an RX-888 after power-on, which loads its
  firmware, no longer fails. `pysdrlib build extio` rebuilds the RX-888 library.

## 0.6.1 (2026-11-30)

### Fixed

- RTL-SDR: a gain, frequency or rate change while samples stream is retried once when USB stalls the control transfer
  (`LIBUSB_ERROR_PIPE`). An RTL-SDR Blog V4 in an LXC container stalled the first control transfer after about a
  second of streaming, every time, and a gain search failed with `rtlsdr_set_tuner_gain_mode failed (-9)`.
- A remote client's `read(latest=True)` looked for the newest samples only among those it had already taken in, so it
  could return old ones, and `wait_available(0)` didn't count what had just arrived. A viewer whose controller started
  receiving after it attached got the oldest samples queued on its first such read.
- Drivers written in Python alone: samples that had arrived but weren't read yet at a retune (or another change of a
  setting) were taken to be from after it. `get_samples` now also returns what a `read` had taken in and not returned.
- A `read` after `get_samples` no longer reports the samples `get_samples` returned as lost.
- HackRF, RTL-SDR, bladeRF and USRP: a radio just opened is put on the receive rate and frequency it reports, as the
  RX-888 already was. Streaming without tuning first got the radio's own power-on settings (a B210 ran at 1 MS/s while
  reporting 10, so its sample times were wrong).
- B210: receiving two channels after one channel failed with a multi-channel alignment error, every first time (UHD does
  this by itself). After any receive error, `stop_rx()` and `start_rx()` now recover, where the next start could fail too.

## 0.6.0 (2026-11-28)

### Breaking

- The radio's own gain control is the gain mode `"agc"` (was `"auto"`): `set_rx_gain("auto")` is pysdrlib measuring a
  gain once, on any radio, and the two are no longer spelled alike.
- **A server also vets the values a client sends.** A `serial`, `serial_number` or `addr` that isn't text, or contains
  `,`, `=` or control characters, and an `index` that isn't a whole number are refused: a comma let a client add any UHD
  device argument (`fpga=`, `fw=`) past 0.5.2's limits.
- A remote client that has lost control now says so: `is_controller` turns False, `write` raises `NotController`,
  `claim()` takes control again or raises `Busy`, and `close()` / `detach()` no longer raise. `open()` arguments are no
  longer silently ignored when the server chooses the radio: they are applied or refused.
- bladeRF: receive and transmit share one sample rate (`caps.shared["rate"]` is "device"); setting either sets both.
- B210: while receiving, a transmit rate or channel count that would move the master clock raises `err.Busy` instead of
  silently pausing reception.
- Drivers: `set_rx_buffer` returns the old stream total, a multi-channel driver delivers its first channel first in each
  round, and out-of-tree extensions must be rebuilt.
- `File.set_path` starts the new file at sample 0 with its own format (unless `fmt` was given; an unknown extension
  raises `err.UnknownFormat`). `open("file", path=X, tx_path=X)` raises `ValueError` instead of erasing the recording.
  A second `ShmStream` of a name already open in this process raises `FileExistsError`. A recording that can't be read
  during playback raises `err.Lost`.
- Writing a float sample of +1.0 to a 32-bit integer format with `scale=True` raises without `clip=True`, as for 16-bit.

### Changed

- `write`'s `timeout` bounds the whole call. A transmit queue that takes nothing for `stall_timeout` raises
  `err.StreamStalled` (`err.Lost` when the device is gone).
- `close()` stops receiving and transmitting first.
- `PYSDRLIB_CACHE` takes precedence for building and finding vendor libraries, and a current cached library is preferred
  over a stale one.
- A driver's gain-stage hook may return the dB it actually set, which is then reported.
- `Sim` changing its rate while receiving resizes its queue, as a radio does. A forked child no longer removes its
  parent's shared-memory stream.
- SigMF reading honours `core:offset`, and `Meta.datetime` is the first sample's time.
- Reopening a `FileSink` (not appending) starts its counts, captures and annotations over.

### Added

- `pysdrlib.open("sim", ...)` takes `channels`, `block_samples` and `sample_format`, as documented.

### Fixes

Building vendor libraries:

- **`pysdrlib build` could exhaust a machine's memory**, starting every compiler at once on Linux and macOS. It now runs
  one per processor, and no more than the available memory (or a container's or systemd unit's cgroup limit) has room for
  at 1 GiB each. `CMAKE_BUILD_PARALLEL_LEVEL` sets the number.
- **The bundled UHD did not compile without UHD's headers already installed**, and with them could compile against
  another version's. Nor did it link with Boost 1.83.
- Rebuilding a library no longer crashes programs that have it loaded, and an interrupted build isn't taken as current.
- `pysdrlib build` and `pysdrlib play` no longer fail without pyzmq installed (every `pysdrlib` command did).

Samples, streams and files:

- Multi-channel streams stay aligned: through an aligned `read` with lost samples, a rate change while receiving, and a
  `write` that times out.
- Events are no longer lost or misplaced in blocks with lost samples; per-stage receive gain setters record them too.
- `write` no longer hangs or spins when the transmit stream dies or is stopped or closed by another thread.
- `flush` discards everything queued, past gaps too. Infinite or very large timeouts wait. `hw_time` stays right after a
  rate change.
- A device closed while streaming starts cleanly when reopened. A refused sample rate leaves the old one reported.
- `sweep` starts the channel it reads and shifts the right way behind an inverting chain; `stream` takes a numpy integer
  channel; transmit gain calls on a receiver raise `err.NotSupported`; the total-gain split is cached again; continuous
  stages with fractional limits stay within them; an unhashable `on_drop` raises `ValueError`.
- Full scale no longer wraps to the opposite extreme in 32-bit integer files.
- `Sim`: a block being made as a setting changed could pass for one made after it, so `find_gain` on a loaded machine
  could settle on the wrong gain.
- Replay: `seek` while stopped updates the reported frequency. `File.set_path` switches an open file properly.
  `FileSink` writes one SigMF capture per frequency change.
- Shared memory and air: closing a stream while another thread reads it no longer crashes; receivers place samples after a
  pause at the right time, keep up when the publisher raises its rate, lose nothing at a retune or close, and don't start
  with old backlog. On Windows a crashed publisher is detected and files in use are retried.

Radios (those marked † not yet confirmed on one):

- HackRF†: each direction keeps its own RF amp setting (transmit could run with the amp on while reporting 0 dB), the
  chosen filter bandwidth survives a rate change, and unplugging during transmit wakes the writer.
- USRP†: no false overflows with Unix or GPS device time; closing during a control call no longer crashes; partial sends
  are completed; a B210 rate change reports what the other direction's rate became.
- bladeRF†: no repeated transmit samples after a USB stall.
- bladeRF† and USRP†: a failed receive stream raises `err.StreamStalled` at once with the library's reason.
- RX-888†: reported gains are those set. RTL-SDR†: gain mode follows `set_agc` and gain changes, and the frequency
  correction survives a reopen. Both: per-stage gain setters take `channel=`.

Remote:

- A relay passes on a far radio's or server's failure instead of leaving reads waiting, and `find_gain` works through one.
- A slow `open` no longer expires other clients' leases; a failed `open` no longer holds the radio, and a closed
  `RemoteDevice` opens again.
- Restarted streams: multi-channel ones keep shared memory and lose nothing, viewers get their first events, frequency
  and rate, settings changed while idle don't discard their start, and `start_rx` on a running stream changes nothing.
- Closing or detaching while another thread reads or writes ends that call cleanly.

## 0.5.2 (2026-11-28)

### Breaking

- The radio's own gain control is the gain mode `"agc"` (was `"auto"`): `set_rx_gain("auto")` is pysdrlib measuring a
  gain once, on any radio, and the two are no longer spelled alike.
- **A server no longer lets a client choose what a driver connects to or opens.** A client may pass a driver a serial, an
  index, a UHD radio's `addr` and a simulated radio's signal; anything else (`tcpiq`'s `host`/`listen`, `file`'s `path` and
  `tx_path`, `shm`'s `directory`, UHD's `args`, positional arguments) is refused with `err.InvalidValue`. Open those
  with `pysdrlib server --open TYPE:KEY=VALUE`, or allow keys with `--allow-arg TYPE:KEY,KEY` (`Server(client_args=...)`).
  It was a way to make a server read or write any file, or connect to any host, for anyone who could reach it.
- A server hosts at most 32 devices (`--max-devices`), refuses requests over 1 MiB, and `Sim` takes at most 8 channels and
  4 Mi samples per block. `pump`, `sweep` and `find` are no longer remote methods, and `find_gain` through a server is
  bounded (each read at most 4 Mi samples and 30 s).

### Changed

- A `socket_subscribers` / `shm_subscribers` count says someone is subscribed, not how many: a server counts a subscribe
  but hears of an unsubscribe only from the last subscriber of a topic.
- Shared-memory stream manifests: the directory is created `0700`, and one owned by another user (or writable by
  others, as a shared `/tmp` would have it) is not believed.

### Added

- `File` and `Formats` can be pickled (a `Formats` member pickles by name). An unpickled `File` keeps its position and
  starts closed, opening at its first read.

### Fixes

- **A message of the wrong shape stopped a server.** One with more than a request's frames killed the C2 thread (so the server
  exited), a device's control thread, or its transmit thread. A forged unsubscribe on a device's RX socket cut off real
  subscribers, and a flood of long subscriptions used gigabytes (a subscription is now at most 128 bytes, and only a device's own
  topics count). A transmit write blocked on a radio that stopped taking samples kept the server from stopping.
- A reader of a shared-memory ring refuses a header the segment cannot hold (a capacity of 0 divided by zero, one near
  2^61 wrapped the size check) and gives up on a writer that keeps spoiling its reads.
- `claim` and `program` text can no longer forge log lines or send escape sequences to a terminal; mDNS announcements with
  bytes that are not UTF-8 no longer stop `discover`; a client maps only shared-memory segments named like a server's.
- `copy.copy(file)` gives a `File` with its own handle and position: it used to share the original's handle.

## 0.5.1 (2026-11-26)

### Added

- **An air that devices transmit into and receive from** (`pysdrlib.air`): `Sim(transmit=True, air="lab")` (or
  `pysdrlib.open("sim", air="lab", transmit=True)`, and a server's `--open sim:air=lab,transmit=true`) transmits into
  it, and every `Sim(air="lab")` hears it, in this process or another on the machine (each transmit channel a
  shared-memory stream): shifted to the receiver's frequency, resampled to its rate, attenuated by the air's
  `loss_db`, then the receiver's gain, noise and ADC. Realtime sims are on the wall clock (transmitting is paced, a
  pause is silence); others count their own samples, so one process is exact and repeatable. Anything can attach
  channels without a sim (`air.tx_channel()`, `air.rx_channel()`). With an air, `transmitted` is not kept
  (`get_tx_stats()` counts what was written).
- A transmitting sim has a transmit gain stage, "PA" (0-47 dB, full scale at 47): `set_tx_gain`, `set_tx_gain_db` and
  `set_tx_pa_gain` scale what it transmits.
- `pysdrlib.find(virtual=True)` lists a simulated radio in each air with a transmitter in it (a transmitting sim from
  its first `write`, not from `open`). An air's transmit channels are `shm` streams that `find()` lists only with
  `virtual=True`.
- `pysdrlib.shm.streams(prefix=)` lists only the streams whose name starts with it.
- **Recordings say how the radio received.** `Device.get_rx_context()` gives a channel's `RxContext`: the frequency over the
  air and the rate, the `caps.Chain` in front of the radio (its LO, and `inverted` when the LO is above the signal and
  the spectrum arrives mirrored), the reference correction (`set_freq_correction`) and clock source, gains, antenna port
  and radio. `FileSink(..., context=)` keeps it in a SigMF recording as `pysdrlib:rx` (an optional `core:extensions`
  namespace), `sigmf.read(...).context` and `File(...).meta.context` give it back, a replayed recording reports it
  (`open("file", ...).get_rx_context()`), `pysdrlib client ... rx/watch -o x.sigmf` writes it (a viewer can ask too),
  and `pysdrlib play --info` prints it. A remote radio on a server older than 0.5.1 raises `NotSupported` saying so
  (`client ... -o x.sigmf` too; a raw recording doesn't ask). Any call to a method the server's pysdrlib doesn't have
  raises `NotSupported` naming the method and the server's version, before it is sent.
- **How well the receiver is known travels with it.** `set_freq_correction(ppm, accuracy=)` (a standard error, ppm;
  `get_freq_correction_accuracy`) and `caps.Chain(lo_accuracy=)` (Hz; `lo_accuracy` in a frontends file: a measured LO's)
  are in `RxContext` (`ppm_accuracy`, `chain.lo_accuracy`), so a reader can say what a frequency read off the samples is
  worth, and `play --info` shows them.
- **Levels in dBm.** `Device.set_level_calibration(offset_db, accuracy=, span=)`: dBm at the antenna port = dBFS (full
  scale |x| = 1 in the complex64 samples) + `offset_db`, made at the gains and frequency current then.
  `RxContext.level_offset` / `level_accuracy` (dB) carry it while the gains (and gain mode) are unchanged and the
  frequency is within `span` (default: the sample rate when it was set); otherwise both are None.
  `get_level_calibration()` says what was set and whether it still `holds`. It crosses the wire, and `play --info`
  shows it.
- **A chain names its feed and channel.** `caps.Chain(polarization="H" | "V" | "RHCP" | "LHCP")` says what the feed takes
  in, and `caps.Chain(channel=)` puts a chain on one channel of a radio whose channels' ports share a name (a B210's RX2
  on channels 0 and 1, a dual-feed LNB's two outputs). Both are keys of a frontends file too, and `get_rx_context(channel=k)`
  gives each channel's chain. Recordings written by 0.5.1 mark `pysdrlib:rx` as version 1.2.0; whatever a
  recording doesn't have reads as None.
- `Device.set_chains([caps.Chain(lo=5.15e9, invert=True)])` puts an LNB or converter in front of a radio on this
  machine: frequencies are over the air from then on (the radio stays where it is tuned, and `get_rx_freq` says what
  that is through the new chain). A remote radio's chains are its server's frontends file: `set_chains` on one raises
  `NotSupported`.
- `pysdrlib.open("sim", realtime=False)` works: `realtime` is taken by `open` as well as the constructor, as `air` and
  `transmit` are (and a server's `--open sim:realtime=false`).

### Fixes

- `set_rx_gain(fraction)` / `set_tx_gain(fraction)` no longer warn "... gain must be a multiple of N": a fraction
  nearly always falls between a stage's steps, so rounding it to one is expected (and with `strict = True` it no longer
  raises). `set_rx_gain_db` still warns when the decibels asked for can't be set exactly.
- A replayed recording's `get_rx_freq()` is the recording's frequency from the start (it was the default, 100 MHz,
  until playback began).
- `file` transmitting in real time paces with `time.perf_counter()`. On Windows before Python 3.13, `time.monotonic()`
  ticks every ~15.6 ms, so `write` could leave more queued than `TX_BUFFER_SECONDS` allows.

## 0.5.0 (2026-11-22)

### Breaking

- The radio's own gain control is the gain mode `"agc"` (was `"auto"`): `set_rx_gain("auto")` is pysdrlib measuring a
  gain once, on any radio, and the two are no longer spelled alike.
- **pysdrlib is now licensed GPL-3.0-or-later** (it was MIT). Releases up to 0.4.6 stay MIT.
- **File format names count the bits of one value (I or Q), as SigMF does, not of the whole sample.** `cf32` is now
  two float32 (numpy `complex64`, a GNU Radio `.cfile`; it was `cf64`). `cf64` was `cf128`, `cf16` was `cf32`, and
  `ci16t` was `ci32t` (likewise for ci4t, ci8t and ci32t). Two's complement is the default (`ci8` is `ci8t`). Code
  that names `cf32` or `cf64` will misread files *without an error*, so check every caller.
- `TcpIq(sample_format=...)` in the constructor is gone. Pass it to `open()` instead:
  `pysdrlib.open("tcpiq", host=..., sample_format="ci16")`.
- Remote: protocol version 4 only. A server refuses a client of another version and says which side to update. Run
  the same pysdrlib version on both ends.
- `Overflow` and `Underflow` moved to `pysdrlib.err` (`pysdrlib.file.err` keeps the names).
- The native extensions lost their Python receive-callback path (`set_rx_callback`, `read_rx_indexed`,
  `rx_available`). This only affects drivers written outside pysdrlib.

### Radios

- **bladeRF 2.0 micro** (`bladerf`): 2 RX and 2 TX channels. Receive is tested on a 2.0 micro xA4 and is lossless
  from 0.52 to 40 MS/s. Transmit is so far checked for plumbing only.
- **tcpiq**:
  - Listening mode (`listen=True`) waits for a client to reconnect (`reconnect_timeout`, default 10 s). A client that
    reconnects takes over the stream, and keepalive drops a dead client in about 5 s.
  - Skips rtl_tcp's 12-byte header (`sdr.rtl_tcp` reports the tuner).
  - Measures the arrival rate (`sdr.measured_rate`, and `sdr.rate_mismatch` against `RATE_TOLERANCE`) and warns (`warn.RateMismatch`) when it disagrees with the
    declared `Fs`.
  - Accepts 4-bit packed (`ci4`) and half-float (`cf16`) streams. `pysdrlib.tcpiq.FORMATS` lists every stream format.
    The format can also be a `Formats` member (`Formats.ci16t`), as File and FileSink take.
  - Connected mode: when the server closes the stream, or stops answering (keepalive notices in about 5 s), a read
    raises `err.Lost` once what arrived has been read. Before, it waited until its timeout.
- **sim** runs on the same native streaming path as the hardware drivers. Its signal is built from tones, noise and
  QPSK bursts, set in `open()` or `configure()`. It can scale with gain and clip like an ADC, and can delay a retune,
  drop samples, stall or disconnect on demand. Each channel has its own gain and strength (`channel_db`).

### Receiving

- A change at a block's first sample (or in a gap just before it) is an `Event` at offset 0 in that block's
  `RxMeta.events`; before, only `RxMeta.freq`/`rate` showed it. After a flush there is still none.
- `err.Lost` raised by `read` carries what that read had received: `.samples` and `.meta`.
- `read(latest=True)` skips what is queued except the newest block, and anything from before the last setting
  change: what a display wants.
- `err.Lost` is raised when the radio is gone: unplugged, or a remote server that no longer hosts it.
- `on_drop` can be set for a single `read`, `stream` or `sweep`. `on_drop="raise"` raises `err.Dropped` carrying the
  block, and `sweep(on_drop="retry")` captures that step again.
- `RxMeta.hw_time` is the radio's own clock at a block's first sample. It is carried to remote clients and relays, and
  into SigMF recordings.
- A retune, rate, gain or bandwidth change is marked at the stream position from before the driver's call, so samples
  that arrive during a slow retune report the new setting.
- `Device.sweep(start, stop, step, count)` takes a list of frequencies, `offset=` (tune off centre, which moves the DC
  spike out of the way) and `skip=`.
- Every device has `is_controller` (always true locally), `id` and `granted` (None locally), so code that handles
  local and remote devices alike doesn't need `getattr`.
- `RxMeta.index_at(k)` (the stream index of a block's sample `k`), `RxMeta.next_index` (the stream index just after a block), `RxMeta.follows(prev)` (it starts where `prev`
  ended, nothing lost or discarded between) and `RxMeta.wall_time` (the radio's clock when it holds a date, else the
  receive time on the wall clock). `index` is documented as the absolute position across gaps.
- `rx_antenna_info()` / `tx_antenna_info()`: each antenna port with its chain, the antenna fitted, whether the
  spectrum comes mirrored there, and whether it is selected.
- `find_gain()` finds and sets the highest receive gain that doesn't clip, for one channel or several, local or remote.
- Gain splitting is cached: a repeated HackRF `set_rx_gain` takes 5 µs instead of 723 µs.
- The native ring copies samples out with its lock released, so a slow reader no longer holds up the driver's thread.

### Shared-memory streams

- **`shm` driver and `pysdrlib.shm.ShmStream`**: a process publishes samples under a name (`ShmStream("rpps.ch3", Fs=,
  cf=)`, then `publish(x, first)`), and any other on the machine receives them like a radio
  (`pysdrlib.open("shm@rpps.ch3")`, listed by `find()`). RxMeta carries the publisher's gaps, its wall-clock time
  (`hw_time`), and a freq or rate event when it retunes; a closed stream raises `err.Lost`.
- The ring under it (`ShmWriter`, `ShmReader`, `fit_capacity`) moved from `pysdrlib.remote.shm` to `pysdrlib.shm`, and
  needs no pyzmq.

### Files

- SigMF: `FileSink` writes `.sigmf-data` and `.sigmf-meta` files, with a capture per retune and an annotation where
  samples were lost. `File` reads the format, rate and frequency back.
- `pysdrlib.open("file", path=...)` plays a recording as a radio (`loop=`, `realtime=`, seek). `tx_path=` records
  what is transmitted. A server can host either.
- Big-endian formats (`ci16_be`, `cf32_be`...), 4-bit packed and half-float formats, and `FileSink(scale=True)`.
- `File.is_open`. A file whose format nothing names raises `err.UnknownFormat` (a `ValueError`), as do an
  unsupported SigMF datatype and an unknown stream format name.
- The format is taken from the file extension (`.cf32`, `.cu8`, `.cfile`...) when none is given.

### Finding and opening radios

- `pysdrlib.discover()` lists radios attached here and on servers (`PYSDRLIB_SERVERS`, or zeroconf). Each comes with
  the target string `open()` takes: `[server/]driver[@serial]`. A malformed target raises `ValueError` up front.
  `Radio.receiving` says whether a hosted radio is streaming.
- `err.NoDevice.reason` says why a server had no radio for a request: `"none_attached"`, `"none_free"`, `"unmet"` or
  `"no_type"` (it travels from the server to the client).

### Command line and remote

- `pysdrlib play REC` describes a recording and shows its power as it plays (`--serve` hosts it like a radio).
- `pysdrlib client ... rx|watch -o FILE` records in any format, or SigMF.
- `server --open TYPE:KEY=VALUE` and `client --arg KEY=VALUE` pass arguments to a device's `open()`.
- `format_antenna` moved from `pysdrlib.remote.cli` to `pysdrlib.base.antennas`, which needs no remote extra.
- Server metrics: `Client.metrics()`, `pysdrlib client ADDRESS stats`, and a periodic log line per streaming device.
- A viewer whose state is older than the server's (it attached before the controller started receiving) has `read`
  ask the server once instead of raising `err.NotStreaming`.
- `RemoteDevice` forwards every public `Device` method. This fixes `split_rx_gain_db` running on the client.

### Fixes

- Building from a source checkout works again (`pip install -e .`, sdist to wheel, cibuildwheel). It was broken since
  hardware timestamps landed.
- A recording played with `realtime=False` could lose whole blocks while a read was copying out of the queue: the
  ring now reports what is being copied (`rx_stats()["reading"]`), and playback waits for that as well.
- `with pysdrlib.open(...) as sdr` no longer warns that the device is already open.
- pysdrlib's warnings point at the caller's line, not at pysdrlib's own code.

### Docs and tooling

- Docs moved to Zensical + mkdocstrings: the reference is the docstrings, and the how-to guides embed the tested
  examples. `AGENTS.md`, `llms.txt` and `llms-full.txt` are for coding agents.
- `tools/builder.py` matches RPPS's and pyspecan's. CI runs on Linux and Windows with Python 3.12, 3.13 and 3.14.
  Releases publish from a GitHub release tagged `vX.Y.Z`.

## 0.4.6 and earlier

See the [tags on GitHub](https://github.com/Anonoei/pysdrlib/tags).
