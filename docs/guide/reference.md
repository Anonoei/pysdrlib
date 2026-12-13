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

Every variable pysdrlib reads, with what it does, is on the [environment page](../reference/environment.md), and every command's options on the [command line page](../reference/cli.md); both are written from the code.

A variable pysdrlib sets itself for a vendor library (`PYSDRLIB_SET_<NAME>` beside it) is marked so a child process can tell it from yours.
