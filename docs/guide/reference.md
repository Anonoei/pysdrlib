# Command line and settings

## Commands

`python -m pysdrlib` is the same as `pysdrlib`; `--help` lists each command's options. There is no `find` command
(`python -c "import pysdrlib; print(pysdrlib.find())"`).

| Command | |
| --- | --- |
| `pysdrlib info` | This installation: version, extensions, libraries, udev, images, radios, environment, and what to do (`--json`) |
| `pysdrlib bench` | How fast this machine converts each sample format and how fast `record` can write each to a drive |
| `pysdrlib ls` | The radios attached to this machine, and those on its USB bus that couldn't be used; `--servers` adds what pysdrlib servers have, with the target of each |
| `pysdrlib completion bash` | A shell completion script (bash, zsh) |
| `pysdrlib calibrate latency rx\|tx\|loopback TARGET [--save FILE]`, `calibrate tx TARGET` | [Measure a radio's start latency, calibrate its transmitter](calibrating.md) |
| `pysdrlib reset TARGET [--force]` | [USB-reset a stuck radio](troubleshooting.md#a-radio-isnt-found) (Linux) |
| `pysdrlib build [DRIVER...] [--all] [--force]` | Show or build [vendor libraries](installing.md#vendor-libraries); in a source checkout, compile the extensions too |
| `pysdrlib update` | Install the latest release |
| `pysdrlib play FILE` | Describe, play or serve a [recording](files.md#pysdrlib-play) |
| `pysdrlib server` | [Host this machine's radios](server.md) |
| `pysdrlib udev` | [Print or install the udev rules](../api/udev.md) |
| `pysdrlib images [NAME]` | [Fetch FPGA and firmware images](../api/images.md) |
| `pysdrlib record TYPE -o FILE` | [Record from a radio to a file](files.md#recording-from-the-command-line) |
| `pysdrlib client ADDRESS COMMAND` | [Use a server's radios](remote.md#command-line) |
| `pysdrlib relay ADDRESS (DEVICE \| --open TYPE)` | [Share a far radio](remote.md#relaying-a-radio-on-another-machine) |
| `pysdrlib discover [--list]` | [Find servers](remote.md#finding-servers) |
| `pysdrlib frontends check FILE` | [Check a frontends file](frontends.md#checking-a-file) |

`server`, `client`, `relay`, `discover`, `frontends` and `play --serve` need `pysdrlib[remote]`.

## Environment variables

| Variable | |
| --- | --- |
| `PYSDRLIB_BUILD=auto` | Build a missing library on first use |
| `PYSDRLIB_CACHE=DIR` | Where libraries are built |
| `PYSDRLIB_STRICT=1` | Every radio opened refuses a value out of range (`err.InvalidValue`) instead of clamping it with a warning (`sdr.strict`; `open(strict=False)` turns it off for one) |
| `PYSDRLIB_SERVERS` | Servers `discover()` asks, separated by commas or spaces |
| `PYSDRLIB_RADIO` | The radio `pysdrlib.open()`, and a command given none (`pysdrlib.options`), opens: a driver or a target (`radiohost/`) |
| `PYSDRLIB_NO_PLUGINS=1` | Ignore drivers from other packages |
| `PYSDRLIB_SHM_DIR=DIR` | Where shared-memory streams are listed (default: `pysdrlib-shm` in the temporary directory) |
| `PYSDRLIB_HW=1` | Run the hardware [tests](../contributing.md#tests) |
| `PYSDRLIB_TX=1` | Let the hardware tests that transmit run too |
| `CMAKE_BUILD_PARALLEL_LEVEL=N` | Build jobs |
| `UHD_IMAGES_DIR=DIR` | USRP firmware and FPGA images of your own |
| `BLADERF_SEARCH_DIR=DIR` | bladeRF FPGA images of your own |
| `PYSDRLIB_IMAGES=auto` | Fetch a radio's missing images when it is opened |
| `PYSDRLIB_UHD_TX_CAL=auto` | A B2xx runs the AD9361's TX quadrature calibration whenever UHD would (it puts a short carrier pulse on the air): see [UHD](../api/uhd.md) |
| `PYSDRLIB_SYSTEM_LIBS=1` | Load the system's libraries before the wheel's (or names, `uhd,hackrf`) |
| `UHD_LOG_CONSOLE_LEVEL` | UHD's console log level |
| `PYSDRLIB_SET_<NAME>` | Written by pysdrlib beside a variable it sets itself, so a child process can tell it from yours |
