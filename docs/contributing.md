# Contributing

How pysdrlib is built and how to add to it. The design is in the package docstrings (the API pages) and `AGENTS.md`; read the rules below before adding to the API.

## Where documentation goes

| Kind | Home |
|---|---|
| What a package, module or call is and why (design, contracts) | its docstring: the API pages render it |
| How to use pysdrlib for a task | a guide in `docs/guide/`, embedding a script from `examples/` with `--8<-- "examples/<name>.py:section"` |
| A runnable, self-checking demonstration | `examples/<name>.py`, run by `tests/unit/policy/test_examples.py` |
| What agents need first | `AGENTS.md`; `llms.txt` / `llms-full.txt` are generated from it and the docstrings |
| What changed per release | `CHANGELOG.md` |

A driver's page is its `__init__.py` docstring. `python tools/builder.py -d` builds the site with `--strict`, so a broken snippet path or docstring cross-reference fails the build.

## Setup and workflow

```
git clone https://github.com/Anonoei/pysdrlib
cd pysdrlib
git switch -c feature/<your feature>
python tools/builder.py -s -c -t     # install with the dev extras, compile the extensions in place, run the tests
```

### `tools/builder.py`

| Flag | Does |
| --- | --- |
| `-s` | Install the package and the dev extras (editable) |
| `-n NAME` | Generate the skeleton of a new driver (`python -m pysdrlib.scaffold`) |
| `-v M\|m\|p\|f` | Open the next major, minor or patch version as `.dev0`, or `f`: make it the release (a dry run without `-r`) |
| `-c` | Compile the extensions in place |
| `-b` | Build the sdist and wheel into `dist/`, and check them with twine |
| `-l` | Install in editable mode |
| `-t` | Run the tests |
| `-d` | Build this site into `site/` |
| `-u` | Upload `dist/` to TestPyPI (PyPI with `-r`) |

`builder.py` is one file, the same in pysdrlib, RPPS and pyspecan, and `tests/unit/policy/test_builder.py` pins it: a change to
it goes to all three. What is pysdrlib's own (`-n`, what `-c` runs, `.dev` versions) is in `tools/builder_local.py`.

Releases are published by CI from a GitHub release tagged `vX.Y.Z`, and the site by `deploy-docs.yml` on every push to
`main`. Between releases the version is the next one's `.devN` (`0.8.1.dev0`), so a server or `discover` shows a build
from dev for what it is: `tools/builder.py -v f -r` makes it the release (`0.8.1`), and after the release
`-v p -r` (or `m`, `M`) opens the next (`0.8.2.dev0`). CI refuses to publish a version that doesn't match the tag.
A release also changes the version `docker/Dockerfile` installs, by hand: the tests fail until it matches. The Tests
workflow builds `docker/Dockerfile.source`, and the release workflow `docker/Dockerfile` once PyPI has the release.

### Build requirements

On Linux and macOS, what `pysdrlib build` needs is under [Build dependencies](guide/installing.md#build-dependencies);
the dev extras come with `python tools/builder.py -s`.

#### The Linux wheels

`python tools/bundle.py` builds the vendor libraries a Linux wheel carries (CI runs it under cibuildwheel). What each
library needs is declared with its recipe (`LIB.bundle` in `pysdrlib/_ext/<driver>.py`). It needs a C
and C++ compiler, `make`, `cmake` 3.24 or newer, `pkg-config` and `patch`, and no vendor `-dev` packages: it downloads
libusb and Boost itself, pinned by checksum.

With `PYSDRLIB_BUNDLE_REUSE=1` it keeps a library it built before in its work folder (`--work`) while nothing that
goes into it has changed: the driver's vendored files, `bundle.py`, `pysdrlib/_ext/`, the compilers, and the flags
(`reuse_key`). The Tests workflow sets it and caches those libraries between runs; the release workflow builds all of
them from source. A recipe input from anywhere else has to be added to `reuse_key`.

To build the wheels as CI does, in its `manylinux_2_28` container, a host needs Docker or Podman
(`CIBW_CONTAINER_ENGINE=podman`), `cibuildwheel` (`pip install cibuildwheel`) and network access; the container has the
rest. aarch64 on an x86_64 host also needs QEMU's user emulation, and is far slower.

```sh
CIBW_BUILD="cp312-manylinux_x86_64" cibuildwheel --platform linux
```

#### The Windows wheels

`python tools\bundle.py` builds the DLLs a Windows wheel carries, and their import libraries, which `setup.py` links
each extension against. Then `pip wheel .` (or cibuildwheel) makes the wheel; without that step the radio extensions
are left out. An install from source with `pysdrlib build` is not supported on Windows.

| What | Version used | Notes |
| --- | --- | --- |
| Visual Studio Build Tools, C++ workload | 18 (MSVC 14.52) | with its CMake and the Windows SDK (10.0.26100) |
| git | | to clone vcpkg |
| Python | 3.14 (64-bit) | the wheel build installs `pybind11` and `numpy` itself |
| [vcpkg](https://github.com/microsoft/vcpkg) | a recent clone | `bootstrap-vcpkg.bat`; set `VCPKG_ROOT` to it |

`bundle.py` has vcpkg build what it needs, statically (`x64-windows-static-md`): libusb 1.0.30, PThreads4W 3.0.0 (HackRF),
Boost 1.92 (UHD) and pkgconf. With Ninja instead of Visual Studio's generator, run from a developer prompt
(`vcvars64.bat`) and set `CMAKE_GENERATOR=Ninja`.

The RX-888's library is built from upstream's Linux (libusb) code, not the Cypress CyUSB3 code upstream uses on MSVC:
see `tools/vendor/extio/CMakeLists.txt`. When trying Windows builds by hand, delete `build\lib.*` and `build\temp.*`
first: setuptools can reuse an extension linked against an older library.

## Repository layout

| Where | What |
|---|---|
| `src/pysdrlib/` | the package: `base/` (`Device` and what every radio shares), a folder a driver, `remote/`, `sim/`, `air/`, `file/`, `shm/`, `_cli/` |
| `src/pysdrlib/_ext/` | how each vendor library is found, built and bundled |
| `csrc/pysdrlib_native/`, `include/` | the C++: drivers' wrappers and the shared streaming core; headers shipped to other programs |
| `tests/unit/<area>/`, `tests/support/` | the tests and what they share |
| `examples/`, `docs/` | scripts the guides embed; the site's pages |
| `tools/` | `builder.py`, generators (`gen_docs.py`, `gen_contracts.py`, `api_level.py`), `vendor.py`, `bundle.py`, benchmarks |
| `docker/`, `.github/` | the server image; the workflows |

The package map, file by file, is in `AGENTS.md`.

## Adding things

| Adding | Files |
| --- | --- |
| a radio | what `python -m pysdrlib.scaffold NAME` writes, then [Adding a driver](api/contributing.md) |
| something every radio does | `base/device.py` or `base/native.py`; `tests/unit/base/test_device_contract.py` or `tests/unit/native/test_native_contract.py` |
| a way of receiving (an override of the `_rx_*` hooks) | the override, and its entry in `RIGS` of `tests/unit/base/test_receive_contract.py` |
| a change to the remote protocol | `remote/protocol.py`, then the ends that speak it: `server.py`/`worker.py`/`publisher.py` and `client.py`/`control.py`/`receive.py`; its tests take `transport` |
| a tuning value | the package's `settings.py`, in the class of the module that reads it |
| an environment variable pysdrlib reads or sets | `pysdrlib._env` at the call that needs it (nothing else touches `os.environ`: a test checks), and the docstring that documents it |
| an API page | `API_PAGES` in `tools/gen_docs.py`, and the nav in `zensical.toml` |

### Adding a driver

`python -m pysdrlib.scaffold my_radio` writes the skeleton (`--python-only` for one without a C++ extension), and
`pysdrlib.testing.check_package("my_radio")` checks it as you fill it in. The whole job, in order, is
[Adding a driver](api/contributing.md) (`pysdrlib.contributing`).

### Vendor libraries

Each driver's vendor library ships as a trimmed snapshot under `src/pysdrlib/<driver>/vendor/`, which
`pysdrlib build` compiles. `tools/vendor.py` makes the snapshots from a pinned upstream tag; bumping a library means
changing `ref` in `tools/vendor/<driver>/vendor.toml` and running `python tools/vendor.py snapshot <driver>`. Check the
result with `pysdrlib build <driver> --force` and the tests.

pysdrlib's own changes to a library are patches, `tools/vendor/<driver>/patches/*.patch` (unified diffs of the snapshot's
directory, `a/` and `b/`), which `snapshot` applies after copying and names in the snapshot's `PROVENANCE`; a bump they no
longer fit stops there to have them redone. Today: libhackrf's `hackrf_set_transfer_queue` (upstream's 4 transfers of 256 KiB
are fixed) and the RX-888 core's `sddc_set_concurrent_transfers` (its USB transfers in flight), so a driver's transfer
length is a setting (`tools/bench_stream.py` measures them). Never edit a snapshot by hand.

## Design rules

For new and changed code. `tests/unit/policy/test_encapsulation.py` checks these, with lists of what broke the first two when it was
written: the lists only shrink.

1. Nothing outside a class reads or writes its `_names`, and nothing outside a package imports its `_names` (the root
   `pysdrlib._env` and `pysdrlib._ext` are everyone's).
2. Packages don't come to need each other.
3. `base/` imports nothing above it: only itself, `err`, `warn`, `logger`, `units` and `_env`.
4. Environment variables are read through `pysdrlib._env`, when they are needed and not at import. A variable that
   switches something on is on for "1", "true", "yes", "on" or "auto". (Writing one a vendor library reads stays with
   the code that needs it.)

## Native kernels

The C++ lives in `csrc/pysdrlib_native/` (a driver's wrapper and the shared streaming core) and `include/` (shared headers: the queues, the ring, the platform's sockets); `src/pysdrlib/include/pysdrlib/` is what `pysdrlib.get_include()` ships (the FFT and `convert/cpu.hpp`). The sample conversions are built for any CPU and with AVX2 and picked at run time (`PYSDRLIB_SIMD` caps it); `tools/bench_kernels.py` keeps a hash of each output per vector level, so a change to the C++ must keep every bit. `python tools/builder.py -c` compiles them in place.

## Settings

A number someone might tune (a timeout, a limit, a block size) goes in its package's `settings.py` (`pysdrlib/settings.py`
for the root modules), in a class named after the module that reads it, with its comment. `tests/unit/policy/test_settings.py`
checks:

- Read it through the module, where it is used: `from . import settings`, then `settings.server.LEASE`. A name
  imported out of a settings file, a module-level or class-level copy, or a default argument would keep the old value:
  give the argument a default of `None` and resolve it in the function.
- A value an object builds something from may be taken once, in its constructor.
- A settings file imports nothing.
- What is never tuned stays beside its code: hardware tables, a standard's numbers, number and file formats, what both
  ends of a protocol must hold. List it in `FIXED` of the test, which fails on any other module-level number.
- What a subclass overrides (a driver's `BUFFER_SECONDS`, `STALL_TIMEOUT`, `RETUNE_SETTLE`) stays a class attribute.

## Testing

`pytest` runs without hardware. Drivers are tested over fakes of their extensions (`tests/support/devices.py`: a `Spec` per
driver puts it under every contract test), and the rest over the simulated radio. Tests for a driver whose vendor
library isn't there are skipped. `ruff check` (syntax errors and pyflakes, configured in `pyproject.toml`; the `dev` extra installs the version CI pins) passes too.

Tests are in `tests/unit/<area>/`: `api` (finding, naming and opening radios), `base` (what every `Device` does),
`native` (the C++), `drivers`, `sim` (and the air), `file`, `streams` (`shm`, `tcpiq`, `udpiq`), `remote`, `cli`, `ext`
(finding, building and stubbing the libraries) and `project` (docs, examples, layering, benchmarks). What they share is
in `tests/support/`. A test file's name is unique across the folders.

- `PYSDRLIB_HW=1 pytest` adds the hardware tests (marked `hardware`). Each skips when its radio isn't attached.
  They only receive: a test that puts a radio on the air is marked `transmit` as well, and also needs `PYSDRLIB_TX=1`.
- `pytest -n auto` runs the tests in parallel, as CI and `python tools/builder.py -t` do: half the cores (all of them
  on CI), or `PYSDRLIB_TEST_WORKERS`. Plain `pytest` runs one at a time, which suits debugging a test.
- `pytest -m benchmark` runs the timing-sensitive checks, which are left out by default.
- `tests/unit/policy/test_examples.py` runs every script in `examples/`; `tests/unit/policy/test_docs.py` checks the docs are complete.

### Benchmarks

The benchmarks are `tools/bench_*.py`, each one a question, as in RPPS and pyspecan. They all run on the simulated
radio, but for `bench_overhead.py --hardware`, `bench_stream.py` and `bench_retune.py`, which run on the radios attached:

| Benchmark | Measures |
| --- | --- |
| `bench_overhead.py` | The sample path's overhead against bare numpy: driver callback, conversion, ring, `get_samples`, the generic `Device` calls, format IO (`--quick`, `--hardware [DEVICE]`, `--group`, `--name`, `--list`) |
| `bench_kernels.py` | The C++ conversions, each format both ways, with a hash of each output per vector level (`hashes-<level>.json`): a change to the C++ must keep every bit |
| `bench_read.py` | One `read`/`read_into` by block size, `meta` off and on: the Python around the native call |
| `bench_files.py` | `FileSink.write` (what `pysdrlib record` does) and `File.read`, per format |
| `bench_remote.py` | What a client receives from a server, over the socket and shared memory: unpaced, and at 20 MS/s |
| `bench_open.py` | `import pysdrlib`, the command, `find()` and opening a radio, cold and warm |
| `bench_stream.py` | **Radios** (receive only): each attached radio's stream by sample rate and by the length of its driver's USB transfers (what a driver's `settings.py` says): start, a flushed gain step, samples from before a change that got through, read jitter, lost samples and CPU (`--device`, `--rates`, `--values`, `--load N`, `--no-sweep`, `--sim`) |
| `bench_retune.py` | **Radios** (receive only): a change of frequency (the call, how long the level takes to settle, a flushed step, samples that leaked through the flush), a `sweep` (per step and MHz a second) and the sample rate (running, and a stop and start), against what the radio declares it discards (`--device`, `--rate`, `--steps`, `--sim`). A signal that varies on its own reads as a leak: measure on a quiet or steady band |
| `bench_vs_numpy.py` | The C++ against the numpy oracles in `tests/support/reference/` |

Timings differ between machines, so each benchmark keeps its results in `.benchmarks/<bench>/` (gitignored), through
`tools/_bench.py` (shared with RPPS and pyspecan):

```sh
python tools/bench_read.py --update-baseline   # this run is the baseline
# ...change code...
python tools/bench_read.py --check             # exit 1 if anything moved the wrong way by more than 25%
python tools/bench_read.py --save              # keep this run in .benchmarks/read/runs/
python tools/bench_read.py --compare FILE      # against a run kept
```

A result counts as worse when it moves the wrong way past its tolerance: `--threshold` (25%) for times and rates, or
the result's own absolute tolerance (dropped samples, delivered fractions). A baseline from another CPU, other native
extensions or other options is compared with a warning. `pysdrlib bench` is the user's version: how fast this machine
converts each format and how fast `record` can write it, saving nothing.

## Documentation

This site is built with [Zensical](https://zensical.org) and mkdocstrings:

```
pip install -e '.[docs]'
python tools/builder.py -d          # API pages, the site into site/, llms.txt and llms-full.txt
python -m zensical serve      # preview (after tools/builder.py -d has written docs/api/)
```

`docs/guide/contracts.md` (which calls wait, raise and clamp) is generated from the code by `tools/gen_contracts.py`, and a test fails
until it is written again after a change that moves one. `docs/api/` is generated (`API_PAGES` in `tools/gen_docs.py`); a new module's page goes there and in `zensical.toml`'s nav.

## Changelog

`CHANGELOG.md` is for people who use the library: what changed per release, in the words of what a program does, The open section is headed `## Unreleased`, and a section's parts come in this order, those that have something: Highlights, Upgrading, Breaking, Added, Changed, Fixed (as in RPPS and pyspecan). A feature says the `API_LEVEL` it came in. Nothing about how the project is built or released belongs in it.

## CI and releases

| Workflow | When | Does |
|---|---|---|
| `tests.yml` | push to `main` / `dev`, pull requests, weekly | the tests on Python 3.10-3.15, Ubuntu and Windows (two shards each), and on Ubuntu with the oldest numpy `pyproject.toml` allows; sdist → wheel and the quickstart in a clean environment, with every vendor library built within 4 GiB; the bundled wheel on Linux (x86_64, arm64) and Windows; the Docker image; the docs build; `ruff check` (syntax errors, pyflakes and import order, as `pyproject.toml` says; ruff is pinned in the workflow and the `dev` extra, bumped by hand) |
| `deploy-docs.yml` | push to `main` | `python tools/builder.py -d` (Zensical) to GitHub Pages |
| `python-publish.yml` | a GitHub release | waits for the commit's Tests run to pass; cibuildwheel; checks the tag against the version; publishes by trusted publishing (which names this file); attaches the libraries' sources; then `docker-publish.yml` |
| `docker-publish.yml` | called by the release; by hand with a tag | builds the release's image from PyPI, tests it, pushes it to ghcr.io and Docker Hub |

No commit is tested twice: a pull request from `dev` shows its push's checks, and a push to `main` whose files already passed on another branch skips the jobs. `PYSDRLIB_TEST_SHARD=1/2` runs every second test, which is how CI splits a pass. Actions are pinned to commits, which Dependabot proposes to move.

To release: check CHANGELOG.md's section against [Changelog](#changelog) and head it with the version and its date (`## 0.12.0 (2026-12-20)`); `python tools/builder.py -v p` (or `m`, `M`) previews the bump and `-r` makes it; merge to `main`; publish a GitHub release tagged exactly `v<version>`.

## Conventions

- **No aliases:** a rename or move drops the old name and fixes the callers. A public call is removed only after a release where it warned.
- **Be explicit:** fix a caller rather than loosen a contract check.
- **Both gain layers, `complex64` everywhere**, tests without hardware: see `AGENTS.md`.
- **Examples live in `examples/`**, scratch stays uncommitted.
