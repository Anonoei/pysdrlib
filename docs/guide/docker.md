# Docker

The `Dockerfile` and `compose.yaml` in the repository's `docker/` folder run a [pysdrlib server](server.md) in a container on a Linux host.
Programs on the host or the network use its radios as they use any server's ([remote](remote.md)). By default the image
installs the released wheel from PyPI (x86_64 and aarch64), which carries the radios' libraries; it can also be
[built from a checkout](#building-from-source). The server runs as an ordinary user (`pysdrlib`, uid 1000).

Docker on macOS and Windows runs containers in a virtual machine, which USB radios don't reach by themselves.

## Starting it

Run the `docker compose` commands here from the `docker/` folder of a copy of the repository.

Once on the host, so that the container's user may open the radios ([udev](#udev)):

```
docker compose run --rm -T pysdrlib udev --group plugdev | sudo tee /etc/udev/rules.d/60-pysdrlib.rules
sudo udevadm control --reload-rules      # then replug
getent group plugdev                     # its number: 46 on Debian and Ubuntu, what compose.yaml has
```

A host with no `plugdev` group: `sudo groupadd plugdev` first. If the number isn't 46, put it under `group_add` in
`compose.yaml`. Then:

```
docker compose up -d                          # build the image and start the server
docker compose run --rm pysdrlib info         # what the container sees, and what to fix
docker compose logs -f                        # the server's log
docker compose down                           # stop
```

On the host, or anywhere the ports are open to ([networking](#networking)):

```
pip install "pysdrlib[remote]"
pysdrlib client list                          # the server's radios
```

Run the same version in the container and in the clients.

A radio has one user at a time. Stop anything on the host that holds it (a `pysdrlib` service, another SDR program)
before the container opens it.

## The image

Each release's image is published to `ghcr.io/anonoei/pysdrlib` and `anonoei/pysdrlib` on Docker Hub (tags `X.Y.Z` and `latest`, for amd64 and arm64):
`docker run --rm ghcr.io/anonoei/pysdrlib info`. `docker compose` builds the same image from the `Dockerfile` the first time
(`--build-arg PYSDRLIB_VERSION=X.Y.Z` for another release).

| To | Run |
| --- | --- |
| Build or rebuild it | `docker compose build` |
| Move to another release | Change `PYSDRLIB_VERSION` in the `Dockerfile`, `docker compose build --pull`, then `docker compose up -d` |
| Move it to a machine without internet | `docker save pysdrlib:release \| ssh HOST docker load` |

The release in the `Dockerfile` has to be 0.10.0 or later: before it, a server let clients transmit without
`--allow-tx`.

## Building from source

`Dockerfile.source` installs the checkout in place of the release, and `compose.source.yaml` makes the server use it:

```
docker compose -f compose.yaml -f compose.source.yaml up -d --build     # as the server
docker build -f Dockerfile.source -t pysdrlib:source ..                 # only the image
```

Give both `-f` files to later `docker compose` commands too, or they act on the release's image.

It builds the radios' libraries from the vendored sources as the release wheels are built
([`tools/bundle.py`](../contributing.md#the-linux-wheels)): the first build takes a while, UHD's most of it, and needs
the network for libusb and Boost. Later builds reuse what hasn't changed. The build context holds only what the package
is built from (`Dockerfile.source.dockerignore`).

## FPGA and firmware images

USRPs, and bladeRFs with no FPGA image in flash, load one from the host. They go into the `cache` volume, which outlives
the container and upgrades:

```
docker compose run --rm pysdrlib images           # what the attached radios need
docker compose run --rm pysdrlib images uhd       # every USRP image
docker compose run --rm pysdrlib images bladerf
docker compose run --rm pysdrlib images --list
```

Without internet, install files you already have ([`pysdrlib.images`](../api/images.md)):

```
docker compose run --rm -v /path/to/files:/in:ro pysdrlib images --from /in
```

A radio with its own FPGA image (some B210 clones) needs UHD told where it is: mount the image and a `uhd.conf`, and
name it with the variable UHD reads.

```yaml
    volumes:
      - ./uhd:/etc/uhd-local:ro                   # uhd.conf, and the images it names by their path in the container
    environment:
      UHD_CONFIG_FILE: /etc/uhd-local/uhd.conf
```

## USB

`compose.yaml` gives the container the host's USB bus:

```yaml
    volumes:
      - /dev/bus/usb:/dev/bus/usb
    device_cgroup_rules:
      - "c 189:* rmw"
```

The volume keeps the device nodes current as radios are plugged and unplugged, and the rule (189 is USB's major number)
lets the container open them. `--device` is not enough: a radio that comes back with a new number, as an RX-888 does once
its firmware is loaded, would be a node the container can't open.

Without compose, from the same folder:

```
docker build -t pysdrlib .
docker run -d --name pysdrlib --init --restart unless-stopped \
  -v /dev/bus/usb:/dev/bus/usb --device-cgroup-rule='c 189:* rmw' --group-add $(getent group plugdev | cut -d: -f3) \
  -v pysdrlib-cache:/home/pysdrlib/.cache -p 127.0.0.1:5555:5555 -p 127.0.0.1:5565-5588:5565-5588 pysdrlib
```

A kernel driver belongs to the host. The DVB driver claims RTL-SDRs; the bundled library detaches it, and if the radio
still can't be opened, blacklist `dvb_usb_rtl28xxu` on the host.

## udev

udev runs on the host, not in the container, and the container's user opens a radio only if the host's device node lets
it:

| Setup | On the host |
| --- | --- |
| As `compose.yaml` has it | The rules granting a group ([starting it](#starting-it)), and that group's number under `group_add` |
| The container as root (`user: root` in the service) | Nothing: root opens any device node |
| Rootless Docker | A rule granting your own user, with `user: root` (the container's root is you) |
| Docker inside an unprivileged LXC container | On the outermost host, `MODE="0666"` for the radio's USB IDs: the nodes belong to nobody inside |

Root needs no host setup, and gives whoever gets into the server the whole bus and more: prefer the group.

`pysdrlib udev` prints the rules for every radio, and `--group` grants a group in place of whoever is logged in
([`pysdrlib.udev`](../api/udev.md)). The host needs no pysdrlib for that.

## Networking

The server listens on one port for commands and three for each radio it hosts. `compose.yaml` uses 5555 and
5565-5588 (eight radios), and publishes them to the host only:

```yaml
    ports:
      - "127.0.0.1:5555:5555"
      - "127.0.0.1:5565-5588:5565-5588"
```

The host's numbers have to be the container's: the server tells clients which ports to connect to.

**For other machines**, drop `127.0.0.1:`. The server asks nobody for a password, so do that only on a network you
trust. Docker publishes ports ahead of the host's own firewall rules (`ufw` among them): to limit who connects, publish
on one address of the host (`"192.168.1.10:5555:5555"`) or filter in the `DOCKER-USER` chain. Through SSH, forward the
ports as for any [server](server.md#options).

**For another container**, put it in the same compose project and use the service's name: `pysdrlib.open("pysdrlib/hackrf")`.
No ports need publishing for that.

**Host networking** is needed for discovery (`--advertise`, `--lan`: mDNS doesn't cross Docker's network) and is the
simplest way to reach a USRP on the network (X310, X410). Replace `ports:` with:

```yaml
    network_mode: host
```

The command's `--bind` then decides who can connect: `tcp://127.0.0.1:5555` for this machine only.

**Shared memory.** A client on the server's machine normally takes samples through shared memory, which a container
doesn't share with the host. A client on the host is told of it, can't attach, and uses the socket
(`transport="zmq"` asks for the socket from the start). That costs more CPU at high rates. A client in a second container
can share it by joining the server's namespaces (as the same user as the server):

```yaml
  pysdrlib:
    ipc: shareable
    shm_size: 512m                       # Docker's default, 64 MB, makes the server's ring short at high rates
  client:
    ipc: "service:pysdrlib"
    network_mode: "service:pysdrlib"     # so that it connects to 127.0.0.1
```

## Options

The command in both Dockerfiles is `server --bind tcp://0.0.0.0:5555 --port-range 5565-5588 --max-devices 8`. To add to
it, give the whole command in `compose.yaml`, or keep the [server's options](server.md#options) and a
[frontends file](frontends.md) beside it:

```yaml
    command: ["server", "--config", "/etc/pysdrlib/server.toml"]
    volumes:
      - ./config:/etc/pysdrlib:ro        # server.toml, frontends.toml
```

```toml
# config/server.toml
bind = "tcp://0.0.0.0:5555"
port-range = "5565-5588"
max-devices = 8
frontends = "/etc/pysdrlib/frontends.toml"
```

Radios only receive unless the server has `--allow-tx` (`allow-tx = true`).
