# pysdrlib for agents

Python wrappers for hardware SDRs. Every radio presents the same `Device` API, and samples are always `complex64`.
It is the radio backend of pyspecan (a spectrum analyzer) and RPPS (a signal processing library). The goal is a lighter,
narrower SoapySDR: each driver wraps its vendor's own library, vendored and built by pysdrlib. There is no generic
bridge. Docs: https://anonoei.github.io/pysdrlib/ (`llms-full.txt` there is this file, every package docstring and the
public signatures in one file).

Read this first: it says where everything is.

## Commands

```
python tools/builder.py -s         # pip install -e '.[dev]' (test and docs extras included)
python tools/builder.py -c         # compile the extensions in place
python tools/builder.py -t         # pytest (no hardware needed)
python tools/builder.py -d         # docs site into site/ (+ llms.txt, llms-full.txt)
python tools/gen_contracts.py     # docs/guide/contracts.md: which calls wait, raise and clamp, read from the code
python tools/api_level.py         # record Device's calls after raising pysdrlib.API_LEVEL (tests/unit/policy/api_level.json)
pytest -n auto                    # in parallel (what CI runs): skips are fine, failures are not
PYSDRLIB_HW=1 pytest              # plus hardware tests, each skipping if its radio is absent
PYSDRLIB_HW=1 PYSDRLIB_TX=1 pytest  # plus the ones that transmit (marked `transmit`)
pytest -m benchmark               # timing checks (deselected by default)
python tools/bench_read.py --check  # benchmarks: tools/bench_*.py (overhead, kernels, read, files, remote, open, stream: a radio's transfers by rate, retune: its frequency and rate changes); --update-baseline first
python tools/dev/api_check.py     # the generic API on a real radio, by eye (tools/dev: hardware check scripts)
pysdrlib build [DRIVER|--all]     # compile the extensions (a checkout), then vendor libraries: status, or build
python examples/quickstart.py     # every example runs on the simulated radio
pysdrlib ls                       # radios attached here, and the drivers
pysdrlib info                     # this installation: libraries, udev, radios, and what to fix
```

## The model in one screen

- `pysdrlib.open("hackrf")` returns the device opened. `pysdrlib.device("sim", channels=2)` constructs one and leaves
  `open()` to you. `find()` lists the radios attached; it only asks the drivers whose library is present.
- `sdr.initialize(freq=..., rate=...)`, `start_rx()`, then `read(n, timeout=, meta=True)`. `read` returns exactly `n`
  samples, plus an `RxMeta` (stream index, gaps where samples were lost, retune events). `stream()` and `sweep()` are
  built on it. `get_samples()` is the low-level "whatever has arrived".
- Every control that differs by direction has `set_rx_*` and `set_tx_*`. There is no `direction=` argument. Every
  control takes `channel=0`. `start_rx(channels=(0, 1))` with `read(n, channel=(0, 1))` returns `(2, n)`.
- `sdr.caps` says what the radio can do. A control it lacks raises `err.NotSupported`. A frequency or transmit rate out of
  range raises `err.InvalidValue`; other values are clamped, or raise with `sdr.strict = True`.
- **A program shouldn't need to know which radio it has.** A fact that differs between radios belongs in `caps` (duplex,
  `max_rate`, a clock, gain ranges that follow the frequency), refined in `_capabilities` for the unit attached.
- **Two gain layers, both kept.** The generic `set_rx_gain(gain)` takes one value: a fraction of the range (portable,
  0-1), `units.dB(30)` or `"auto"`. *And* each driver's own per-stage setters (`set_rx_lna_gain`...), generated from
  `CAPS` stage names, with `set_rx_gain_db(db, stage)`. Never remove one for the other.
- **Samples are `complex64` everywhere.** Drivers convert in C++. Never introduce a `complex128` intermediate.
- Transmit: `start_tx()`, then `write(complex64 at full scale ±1)`. `write` blocks on a bounded queue and
  `get_tx_stats()` counts underruns.

## Where things are

### Package map

| Where | What |
| --- | --- |
| `pysdrlib/__init__.py` | Re-exports: `find`, `open`, `capabilities`, `device`, `register`, `discover`, `record`, `require`, `require_api`, `has`, `API_LEVEL`, `Device`, `DeviceInfo`, `Radio`, `Recording`, `Capabilities`, `Range`, `Setting`, `Chain`, `SampleFormat`, `sample_format`, `clip_fraction`, `RxMeta`, `RxContext`, `Event`, `File`, `FileSink`, `PreRoll`, `Formats`, `get_include`, `err`, `warn` |
| `devices.py` | The driver registry (`ls`, `get`, family names such as `uhd` (`families`, `resolve`); entry points `pysdrlib.drivers`), `find`, `open`, `device`, `register`, `DeviceInfo`; the registry's code is `_registry.py` |
| `images.py` | `pysdrlib images`: pinned FPGA/firmware downloads (update with a vendored UHD or libbladeRF bump) |
| `fft.py` | `pysdrlib.fft`: the FFT of `include/pysdrlib/fft` for Python (batches, plans kept, threads, `framed_psd`); its loops are `csrc/pysdrlib_native/include/dsp/fft_batch.hpp`, bound in `samples_pybind.cpp` |
| `units.py` | Frequencies, counts, times, sizes and dB as people write them (`Quantity`, `parse_*`, `format`), public for downstream |
| `group.py` | `RxGroup`: radios started at one time of a shared clock, read aligned (refuses hardware unless told to) |
| `recording.py`, `status.py` | `pysdrlib.record` (what `pysdrlib record` runs); the progress line. Both public |
| `err.py`, `warn.py`, `logger.py` | pysdrlib's exceptions, warnings and loggers |
| `settings.py`, `<package>/settings.py` | Tuning values, a class a module (`docs/contributing.md`, Settings) |
| `_env.py` | The one place environment variables are read and written |
| `_compat.py` | What the oldest supported Python lacks (`StrEnum`, `warnings.warn`'s `skip_file_prefixes`), once |
| `udev.py`, `_update.py` | `pysdrlib udev` and `pysdrlib update` |
| `info.py`, `bench.py` | `pysdrlib info` (what is installed and ready, with the fix for what isn't) and `pysdrlib bench` (format and drive speed); public, so a program's own report embeds them |
| `__init__.py` imports | Lazy (`_EXPORTS`): a new export goes there, in the `TYPE_CHECKING` block and `__all__` |
| `options.py` | The command line options that name a radio, open it and tune it (`pysdrlib record`, and downstream commands): nothing in it exits, so a GUI uses it too |
| `controls.py` | A radio's receive controls built from `caps` (gain, stages, filter, settings...), listed and applied by key, for a program's controls panel |
| `choose.py` | Which radio meets `need` and is nearest `want` (`open`, here and on a server) |
| `targets.py` | `discover()` and target strings (`"hackrf@SERIAL"`, `"host/hackrf-0"`, `"*/"`) |
| `base/device.py` | `Device`: the API every driver presents, and the generic logic (gain and tuning, range checks, `read`/`stream`, the hooks a driver overrides); what it delegates to is below |
| `base/lifetime.py` | The open devices, closed at exit and on signals |
| `base/gain.py` | Gain arithmetic (pure): the split of a total, the settings a device can make, `clip_fraction` |
| `base/sweep.py`, `base/gainsearch.py`, `base/loopback.py` | The `sweep`, `find_gain` and latency-measurement algorithms, over a device's public calls (documented on `Device`) |
| `base/_device_*.py` | The rest of `Device`, a mixin a subject: `tuning`, `gain`, `controls`, `info`, `stream`, and `hooks` (what a driver overrides) |
| `base/rxstate.py`, `base/tx.py` | The receive stream's state (indices, discards, changes, timestamps, `RxMeta`, lining channels up); the transmit queue state and `write`'s loop |
| `base/native.py` | `NativeDevice`: a `Device` over a compiled extension that streams on its own thread without the GIL |
| `base/caps.py` | `Capabilities`, `Range`, `GainStage`, `Setting`: what a driver declares (`CAPS`) |
| `base/stream.py` | `RxMeta` (index, gaps, events, time, hw_time), `Event` |
| `base/formats.py`, `base/convert.py` | Sample formats on disk and wire (`cf32`, `ci16`, `cu8`...), raw-to-complex64 conversion |
| `base/io.py`, `base/antennas.py`, `base/watchdog.py` | Sample file layouts on disk; antenna standards by name; stream statistics and stall detection |
| `<driver>/` | `rtl_sdr`, `hackrf`, `uhd` (the drivers `b210`, `x310`, `x410`; `uhd` is their family name), `bladerf`, `extio` (RX-888), `tcpiq`, `udpiq` (their sockets are read in C++), `shm` (Python only): `__init__.py` (docstring = the radio's page, `Device`, or a family's `DRIVERS`, and `find`), `<module>.py` (the class), `lib/` (the extension import), `vendor/` (the vendored library) |
| `_ext/<driver>.py` | `LIB` (how the vendor library is found or built, and bundled into a wheel) and `get()` (the extension, for setup.py); `_ext/build.py` is `pysdrlib build`, `_ext/utils.py` the shared loading and building, `_ext/stubs.py` the type stubs |
| `csrc/pysdrlib_native/<driver>/` | C++: `<name>_device.hpp/.cpp` (the wrapper) and `<name>_pybind.cpp`; `csrc/pysdrlib_native/include/` is shared (queue, shm ring, the polled-library `ThreadedDevice`, the platform's sockets in `hardware_sockets.hpp`), and `src/pysdrlib/include/pysdrlib/` is shared with programs (`get_include()`: the FFT and `convert/cpu.hpp`); the sample conversion's loops are `include/convert/loops.inl`, built for any CPU and with AVX2 (`csrc/pysdrlib_native/convert/`, linked into every extension by setup.py's build_ext) and picked at run time (`PYSDRLIB_SIMD` caps it) |
| `include/` | C++ headers shipped for other programs' extensions (`pysdrlib.get_include()`; RPPS builds them): `pysdrlib/fft/`, the FFT the DDC runs on (`fft.hpp` says how to build and call it), compiled into pysdrlib's own extensions from `csrc/pysdrlib_native/fft/` for any CPU and with AVX2. Its `kernel.inl` may use no library inline functions |
| `sim/` | A simulated radio on the real native streaming path: tones, noise, bursts, channels, drops/stalls on demand; with `air=` it transmits into and hears an air. Its `Device` hooks are `sim/_hooks.py` |
| `air/` | `Air` (a name and its settings) and the `TxChannel`/`RxChannel` a device attaches to transmit into it or receive from it, across processes (each transmit channel a `shm` stream) |
| `file/` | `File`, `FileSink`, SigMF, `PreRoll` (the last seconds of a stream, written when something happens), `Replay` (`open("file", path=...)`: a recording as a radio, and transmit into a file) |
| `shm/` | Streams in shared memory: `ShmStream` publishes under a name (ring + JSON manifest), the `shm` driver receives it (`open("shm@NAME")`); `ring.py` (`ShmWriter`/`ShmReader`) is also the remote server's local transport |
| `remote/` | ZeroMQ server/client, controllers and viewers, shared-memory transport on one machine, relays, mDNS discovery, the `pysdrlib server/client/relay/discover` commands. Server side: `server.py` (control socket, leases), `worker.py` (a hosted device), `publisher.py` (its stream out), `relay.py`, `taps.py` (a tap of a hosted device, hosted as one), `inventory.py` (which radio), `service.py` (`--config`, `--install-service`). Client side: `client.py` (`RemoteDevice`), `receive.py` (socket or shm), `control.py` (`Client`). `_server_*.py` and `_client_*.py` are mixins of `Server` and `RemoteDevice` |
| `testing.py`, `contributing.py`, `scaffold.py` | Driver checks (`check_driver`, `check_package`), the driver-writing guide (a docstring), the skeleton generator |
| `cli.py`, `_cli/` | The `pysdrlib` command (`build`, `play`, `server`, `client`...); the code of `ls`, `play`, `record`, `reset` and `completion` |

### Where new code goes

- **A new radio**: `python -m pysdrlib.scaffold NAME` (or `--python-only`, `--out-of-tree`), then follow
  `pysdrlib.contributing` step by step. `pysdrlib.testing.check_package(NAME)` checks the work, and a `Spec` in
  `tests/support/devices.py` puts the driver under every contract test. The driver's `__init__.py` docstring is its docs page:
  specs, setup, quirks. Add a row to README's device table, and the page to `API_PAGES` in `tools/gen_docs.py` and to
  `zensical.toml`'s nav.
- **A generic feature** (anything every radio should do) goes in `base/device.py` or `base/native.py`, with tests in
  `tests/unit/base/test_device_contract.py` / `tests/unit/native/test_native_contract.py`. These run on every driver's fake.
- **Remote/protocol** changes go in `remote/`; `remote/protocol.py` documents the sockets and framing. A client fixture
  takes `transport`, so its tests run over the socket and over shared memory.
- **Receive behaviour** (what `read`, `latest`, `flush` and `wait_available` promise) is tested in
  `tests/unit/base/test_receive_contract.py` on every way of receiving: a new override of the `_rx_*` hooks goes in its `RIGS`.
- A vendor library update: `tools/vendor.py snapshot DRIVER` after bumping `ref` in `tools/vendor/DRIVER/vendor.toml`.
  Snapshots replace git submodules.

### Adding to the API

A feature is not done until a program can use it without a workaround. pyspecan and RPPS each had to work around a half
of a feature that was here; most of what was asked of this library was the other half. For every public call:

- **The setter has its reader**: `set_x` has `get_x` (or `is_x`), and so does the remote client (`remote/protocol.py`). `test_api_shape.py` fails
  on a setter with none; one that is read elsewhere goes in its `SETTERS_READ_ELSEWHERE` with where.
- **A change says so**: a setting that changes while receiving is an `Event` (`SETTING_KINDS`), and a control set is counted
  (`_control_changed`). Nothing slow or stateful happens inside a call that doesn't say it (a gain search is `find_gain`, or
  asked for with `inline=`), and nothing a caller must notice goes unsaid, with no warning, in a log line.
- **A control says where it goes**: a `Setting` has its `group`, `advanced` and `when`; a `Control` of `controls.py` too.
- **A name is an enum or a table, not a string compared in a chain** (`units.GainMode`, `controls._SETTERS`).
- **The level is raised**: `pysdrlib.API_LEVEL` goes up by one when `Device`'s calls change (a call or a keyword added),
  then `python tools/api_level.py` records the shape; the test says so. A program asks `pysdrlib.has("read.at_gain")`
  or `pysdrlib.require_api(2)` instead of pinning a release, so the changelog says the level a feature came in.
- **Compatible**: a call is added or given a keyword with a default. One is removed or changed in meaning only after a
  release where it warned (`err.warn`), and the changelog's Upgrading says so: a downstream's pin is `pysdrlib>=X,<1`
  and no tighter, which only holds while this does.
- **A downstream workaround is a bug here**: when pyspecan or RPPS works around something missing, the call that would remove it
  is a request to this library, whatever the workaround costs them. When asked what else is missing, ask what they work around.

## Where to read more

| Question | Read |
| --- | --- |
| Every `Device` method | `pysdrlib.base.device` |
| What a driver declares; ranges, gain stages | `pysdrlib.base.caps` |
| Writing a driver, step by step | `pysdrlib.contributing` |
| One radio's specs, setup and quirks | `pysdrlib.<driver>` package docstring |
| Remote semantics: ownership, need/want, shm, relay, wire formats | `pysdrlib.remote` |
| File formats, SigMF, replay | `pysdrlib.file`, `pysdrlib.base.formats` |
| How to use it, with code | `docs/guide/` (installing, receiving, controls, transmitting, calibrating, files, remote, server, docker, frontends, simulating, custom-drivers, troubleshooting, reference) |
| Running a server in Docker | `docker/` (the release image, one built from the checkout, compose files) and `docs/guide/docker.md` |

## Conventions

- Tests run without hardware: drivers run over fakes of their extensions, and everything else over `sim`. Hardware
  tests are opt-in and skip per device.
- A wheel carries the vendor libraries (`tools/bundle.py` -> `pysdrlib/_libs/`, checked by `tools/check_bundled.py`):
  all of them on Linux and Windows (where the extensions link their import libraries). Source
  installs build them with `pysdrlib build`. Building the wheels: Build requirements in `docs/contributing.md`.
- Importing a driver never builds anything. A missing library fails with a message naming `pysdrlib build`
  (`PYSDRLIB_BUILD=auto` builds on first use).
- `find()` probes no network unless given `addresses=`. USB radios come first, and network/PCIe radios are opt-in. No
  SoapySDR.
- A class too large for one file is split into mixins in private sibling modules (`_name_part.py`). The docs and the
  design tests count them as that one class.
- No backwards-compatibility aliases: rename, then fix the callers.
- Docs have one home per kind:
  - concepts and reference live in docstrings, which are the API pages
  - how-to lives in `docs/guide/*.md`, which embed `examples/*.py` (tested by `tests/unit/policy/test_examples.py`)
  - orientation lives here
  - what changed per release lives in `CHANGELOG.md` (the site's Changelog page): add a line under the unreleased
    version for anything a user would notice, breaking changes first
- Other sessions may edit the same working tree: don't commit or revert changes you didn't make.
