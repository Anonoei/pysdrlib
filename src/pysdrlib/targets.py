"""Finding radios, here and on servers, and naming each with one string `pysdrlib.open` takes

    for r in pysdrlib.discover():          # attached here, and on the servers in PYSDRLIB_SERVERS
        print(r.label, r.target, r.state, r.controlled)
    sdr = pysdrlib.open(r.target)

A target is `[server/]device`:

| Target | Opens |
| --- | --- |
| `<driver>` | the first radio of that driver attached here |
| `<driver>@<serial>` | the one with that serial (or the end of it) |
| `radiohost/<driver>-0` | the device a server hosts as `<driver>-0`: attach to it (receive; `claim=True` to control it) |
| `radiohost:5556/<driver>@<serial>` | a radio attached to that server: it opens it, and you control it |
| `radiohost/<driver>` | any radio of that driver the server has (or can open) |
| `radiohost/` | whichever of the server's radios fits (`need`, `want`) |
| `*/`, `*/<driver>` | the same, of every server on the local network (`pysdrlib.open` only) |
| `a,b/`, `a,b/<driver>` | the same, of the servers named: the best one is opened (`pysdrlib.open`, `--remote` given twice) |
| `tcp://10.0.0.5/<driver>@<serial>` | the same with a scheme |
| `ipc:///run/pysdrlib/c2/sim-0` | over a local socket (its path ends at the last `/`, so an ipc target names a device) |
| `tcpiq://host:port`, `tcpiq://:port` | raw I/Q over TCP (the `tcpiq` driver): connect to a sender, or listen for one |
| `udpiq://:port`, `udpiq://host:port` | raw I/Q in UDP datagrams (the `udpiq` driver): on every interface, or that address or multicast group |

A server is `host`, `host:port` (port 5555 when left out) or a ZeroMQ endpoint (`tcp://...`, `ipc://...`).
`PYSDRLIB_SERVERS` lists the servers `discover` asks by default, separated by commas or whitespace.
"""
import concurrent.futures
import re
import socket
import urllib.parse
from urllib.parse import urlsplit
from dataclasses import dataclass, field
from typing import Optional

from . import logger
from . import _env
from . import settings

SERVERS_ENV = "PYSDRLIB_SERVERS"
RADIO_ENV = "PYSDRLIB_RADIO"   # the radio `pysdrlib.open()` (and a command given none) opens: a driver or a target

_log = logger.new("targets")


@dataclass(frozen=True)
class Target:
    """A parsed target: `server` (a ZeroMQ endpoint, None: this machine), `device` (a driver name, or the id of a device a
    server hosts; None: whatever the server picks) and `serial`"""
    server: Optional[str]
    device: Optional[str]
    serial: Optional[str] = None

    def __str__(self):
        return format_target(self.server, self.device, self.serial)


_HOST = re.compile(r"^(?P<host>\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.-]+)(?::(?P<port>\d+))?$")
_SCHEMES = ("tcp", "ipc", "inproc")


def endpoint(server: str) -> str:
    """A server as a ZeroMQ endpoint: "radiohost" -> "tcp://radiohost:5555", "radiohost:5556" -> "tcp://radiohost:5556";
    an endpoint (tcp://, ipc://...) is kept, with the default port added to a tcp:// one without. Raises ValueError
    for anything else: a tcp server is host[:port] (an IPv6 host in brackets), an ipc one a path"""
    text = str(server).strip()
    server = text[:-1] if text.endswith("/") and not text.endswith("://") else text
    if not server:
        raise ValueError("an empty server address")
    if "://" not in server:
        server = "tcp://" + server
    scheme, rest = server.split("://", 1)
    if scheme not in _SCHEMES:
        raise ValueError(f"server {text!r}: the scheme is one of {', '.join(_SCHEMES)}, not {scheme!r}")
    if scheme != "tcp":
        if not rest.strip("/"):
            raise ValueError(f"server {text!r} has no path")
        return server
    m = _HOST.match(rest)
    if not m:
        raise ValueError(f"server {text!r}: a tcp server is host or host:port")
    if m["port"] is not None and not 0 < int(m["port"]) < 65536:
        raise ValueError(f"server {text!r}: port {m['port']} is out of range")
    return server if m["port"] is not None else f"{server}:{settings.targets.PORT}"


def short(server: str) -> str:
    """How a server is written in a target: "tcp://radiohost:5555" -> "radiohost", "tcp://host:5556" -> "host:5556"
    (other endpoints as they are)"""
    server = endpoint(server)
    if server.startswith("tcp://"):
        rest = server[len("tcp://"):]
        return rest[:-len(f":{settings.targets.PORT}")] if rest.endswith(f":{settings.targets.PORT}") else rest
    return server


def is_target(text) -> bool:
    """Whether a string `pysdrlib.open` takes is a target ("<driver>@<serial>", "server/<device>", "tcpiq://host:port",
    "udpiq://:port")
    rather than a driver's name"""
    return isinstance(text, str) and ("/" in text or "@" in text)


def split_servers(text):
    """`"a,b/driver"` (several servers to pick among: `pysdrlib.open("a,b/")`) -> (["a", "b"], "driver"); None for anything else
    (one server, a stream URL, a driver). Each server is an address as `endpoint` takes it"""
    if not isinstance(text, str) or "," not in text or "/" not in text or is_stream(text):
        return None
    head, _, rest = text.rpartition("/")
    if head.endswith(":") or "//" in head.replace("://", ""):   # (a URL's own path, not several servers)
        return None
    found = [part.strip() for part in head.split(",") if part.strip()]
    if len(found) < 2:
        return None
    return [endpoint(server) for server in found], rest


_SERVER_LIKE = re.compile(r"^(tcp|ipc|inproc)://|^\[?[\w.\-:]+\]?:\d{1,5}$|^\d{1,3}(\.\d{1,3}){3}$|^[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9\-]*[A-Za-z0-9])?)+$")

_FILE_SUFFIXES = {"sigmf", "sigmf-data", "sigmf-meta", "json", "wav", "iq", "raw", "bin", "dat", "txt", "toml", "csv", "npy"}

def is_server_address(text) -> bool:
    """Whether `text` is written as a server's address rather than a driver's name or a target: "192.168.1.10:5555",
    "radiohost:5556", "10.0.0.5", "radiohost.lan" (a name with a dot: no driver has one), "tcp://host", "ipc:///run/pysdrlib" (a bare
    host name is not told from a driver's: the server is "radiohost/")"""
    if not isinstance(text, str) or not _SERVER_LIKE.search(text.strip()):
        return False
    from .base.formats import EXTENSIONS
    last = text.strip().rpartition(".")[2].lower()   # (a file's name: "capture.sigmf", "rec.cf32")
    return not ("://" not in text and ":" not in text and (last in EXTENSIONS or last in _FILE_SUFFIXES))


STREAMS = ("tcpiq", "udpiq")   # the URL schemes that name a stream of raw I/Q (the driver of the same name)


def is_stream(text) -> bool:
    """Whether a string is a stream URL ("tcpiq://host:port", "udpiq://:port"): one source, opened by its driver"""
    return isinstance(text, str) and text.partition("://")[0] in STREAMS and "://" in text


def parse_stream(text: str) -> tuple:
    """A stream URL -> (driver, its open arguments). "tcpiq://host:port": connect to a sender; "tcpiq://:port": listen
    for one. "udpiq://:port": receive datagrams on every interface; "udpiq://host:port": on that address, or join that
    multicast group. Raises ValueError for anything else"""
    parts = urllib.parse.urlsplit(str(text))
    try:
        port = parts.port
    except ValueError:
        port = None
    if parts.scheme not in STREAMS or port is None or parts.path.strip("/") or parts.query or "@" in parts.netloc:
        raise ValueError(f"{text!r} is not tcpiq://host:port (a sender to connect to), tcpiq://:port (listen for one), "
                         "or udpiq://[host]:port (datagrams to receive)")
    if parts.scheme == "udpiq":
        return "udpiq", {**({"host": parts.hostname} if parts.hostname else {}), "port": port}
    return "tcpiq", {**({"host": parts.hostname} if parts.hostname else {"listen": True}), "port": port}


def parse_target(text: str) -> Target:
    """`[server/]device[@serial]` -> Target (see the module's table). A server alone ("tcp://radiohost", "radiohost/") has
    no device: the server picks"""
    text = str(text).strip()
    if not text:
        raise ValueError("an empty target")
    scheme_only = "://" in text and "/" not in text.split("://", 1)[1]
    if scheme_only:
        server, device = text, ""
    elif "/" in text:
        server, device = text.rsplit("/", 1)
    else:
        server, device = None, text
    serial = None
    if "@" in device:
        device, serial = device.split("@", 1)
        serial = serial or None
    if server is not None:
        server = endpoint(server)
    if server is None and not device:
        raise ValueError(f"target {text!r} names no device")
    return Target(server, device or None, serial)


def format_target(server: Optional[str], device: Optional[str], serial: Optional[str] = None) -> str:
    """The target string for a device (None: whatever the server picks) on `server` (None: this machine)"""
    name = (device or "") + (f"@{serial}" if serial else "")
    return name if server is None else f"{short(server)}/{name}"


def _own_hosts() -> set:
    """What this machine is called: its name, loopback and the address of each of its interfaces (a server here is announced
    on one of them, and may be named by another)"""
    host = socket.gethostname().lower()
    names = {"localhost", "127.0.0.1", "::1", host, host.split(".")[0]}
    try:
        import ifaddr
        names |= {str(ip.ip).lower() for adapter in ifaddr.get_adapters() for ip in adapter.ips if isinstance(ip.ip, str)}
    except Exception:   # no ifaddr: the addresses its name resolves to
        try:
            names |= {str(info[4][0]).lower() for info in socket.getaddrinfo(host, None)}
        except OSError:
            pass
    return names

def same_server(server: str, own=None) -> str:
    """The endpoint a server is known by, one for each: a server on this machine is `tcp://127.0.0.1:<port>` whichever of its
    addresses names it (it is listed by the address it was given, and again when it announces itself on another)"""
    server = endpoint(server)
    if not server.startswith("tcp://"):
        return server
    parts = urlsplit(server)
    if (parts.hostname or "").lower() in (_own_hosts() if own is None else own):
        return f"tcp://127.0.0.1:{parts.port}" if parts.port else "tcp://127.0.0.1"
    return server

def distinct_servers(servers) -> list:
    """`servers` (endpoints or addresses) once each, in order, the first name of a server kept: one on this machine named by
    two of its addresses (127.0.0.1, and the one it announces itself on) is one server"""
    own, seen, out = _own_hosts(), set(), []
    for s in servers:
        s = endpoint(s)
        key = same_server(s, own)
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out

def servers(value=None) -> list:
    """The server endpoints in `value` (a string of addresses separated by commas or whitespace, or a list of them), or
    in $PYSDRLIB_SERVERS when it is None: each once, in order. Raises ValueError for an entry that names a radio
    ("radiohost/<driver>"), not a server, saying so"""
    if value is None:
        value = _env.get(SERVERS_ENV)
    parts = re.split(r"[,\s]+", value) if isinstance(value, str) else [str(v).strip() for v in value]
    out = []
    for part in filter(None, parts):
        rest = part.split("://", 1)[1] if "://" in part else part
        if "@" in rest or ("/" in rest.rstrip("/") and not part.startswith(("ipc://", "inproc://"))):
            raise ValueError(f"a server is an address without a radio (radiohost, host:port, tcp://host:port), not {part!r}")
        out.append(endpoint(part))
    return distinct_servers(out)


_servers = servers   # (discover's argument has the name)


@dataclass(frozen=True)
class Radio:
    """A radio `discover` found. target: what `pysdrlib.open` takes to open it. state: "attached" (nobody has it open:
    opening it makes you its controller), "hosted" (a server has it open: you attach to its stream; see `controlled`)
    or "openable" (a kind of device the server can open that isn't a radio it lists: simulated, network, files...).
    controlled: whether a client controls a hosted one (None otherwise), and `program` which. receiving: whether a
    hosted one is streaming (None otherwise). antennas: what is known of
    the receive chains ([{"port", "name", "antenna"}]: the antenna's description, or None). fixed: its frequency and
    rate are the source's and can't be set (`caps.fixed`: a shared-memory stream)"""
    label: str
    target: str
    state: str
    driver: str
    serial: Optional[str] = None
    server: Optional[str] = None
    id: Optional[str] = None
    controlled: Optional[bool] = None
    program: Optional[str] = None
    antennas: tuple = ()
    receiving: Optional[bool] = None
    fixed: bool = False
    extra: dict = field(default_factory=dict, compare=False)

    def describe_antennas(self) -> list:
        """What is known of its receive antennas as lines of text, one a port (`RX2: ANT500 (Whip / monopole, ...)`)"""
        from .base.antennas import describe_port
        return [line for line in (describe_port(a.get("port"), a.get("antenna"), a.get("name")) for a in self.antennas) if line]

    def describe(self) -> str:
        """One line for a list or a picker: what it is, where, and in what state ("sim-0 sim on radiohost
        (receiving 433.92 MHz at 2 MS/s, controlled by pyspecan)"); `target` opens it"""
        if self.server is None:
            return self.label
        where = short(self.server)
        if self.state == "openable":
            return f"a new {self.driver} on {where}"
        if self.state == "attached":
            return f"{self.label} (attached, not open)"
        from . import units
        freq, rate = self.extra.get("freq"), self.extra.get("rate")
        tuned = f" {units.format(freq, 'Hz')} at {units.format(rate, 'S/s')}" if freq and rate else ""
        who = (f"controlled by {self.program}" if self.program else "controlled") if self.controlled else "free"
        return f"{self.id} {self.driver} on {where} ({'receiving' + tuned if self.receiving else 'idle'}, {who})"


def _chains(chains):
    return tuple({"port": c.get("port"), "name": c.get("name"), "antenna": c.get("antenna")}
                 for c in chains if c.get("direction", "rx") == "rx")


def _local_antennas(driver):
    def chains():
        from . import devices
        caps = devices.get(driver).Device().caps
        return _chains([{"direction": c.direction, "port": c.port, "name": c.name, "antenna": c.describe()}
                        for c in caps.chains])
    return logger.attempt(_log, chains, (), f"the antennas of {driver}")


def _fixed(driver):
    """Whether the driver's frequency and rate are its source's to say (`caps.fixed`), as far as this installation knows it"""
    def read():
        from . import devices
        return bool(devices.get(driver).Device().caps.fixed)
    return logger.attempt(_log, read, False, f"whether {driver} can be tuned")


def _local(virtual):
    from . import devices
    out = []
    for info in devices.find(virtual=virtual):
        out.append(Radio(label=info.label, target=format_target(None, info.driver, info.serial), state="attached",
                         driver=info.driver, serial=info.serial, antennas=_local_antennas(info.driver), fixed=_fixed(info.driver),
                         extra=dict(info.extra)))
    return out


def _remote(server, timeout):
    from .remote import Client
    with Client(server, timeout) as c:
        listing = c.listing()
    where = short(server)
    out = []
    for d in listing.get("devices", []):
        serial = d.get("serial")
        label = f"{d.get('name') or d['type']}{f' {serial}' if serial else ''} ({d['id']}) on {where}"
        out.append(Radio(label=label, target=format_target(server, d["id"]), state="hosted", driver=d["type"], fixed=_fixed(d["type"]),
                         serial=serial, server=server, id=d["id"], controlled=bool(d.get("controlled")),
                         program=d.get("program"), antennas=_chains(d.get("chains", [])),
                         receiving=bool((d.get("state") or {}).get("rx")),
                         extra={k: d.get(k) for k in ("freq", "rate", "state", "health") if k in d}))
    from .remote import protocol
    for a in protocol.free_units(listing):
        out.append(Radio(label=f"{a['label']} on {where}", target=format_target(server, a["driver"], a.get("serial")),
                         state="attached", driver=a["driver"], serial=a.get("serial"), server=server,
                         fixed=_fixed(a["driver"])))
    attached = {a["driver"] for a in listing.get("available", [])}
    for t in protocol.openable(listing):
        if t not in attached:
            out.append(Radio(label=f"{t} on {where}", target=format_target(server, t), state="openable", driver=t,
                             server=server, fixed=_fixed(t)))
    return out


def _unseen(radios, seen) -> list:
    """The `radios` of a server not listed already by another: a unit with a serial is one physical radio (its driver and
    serial) whichever server, or address of it, reached it. `seen` keeps the units listed"""
    out = []
    for r in radios:
        key = (r.driver, r.serial) if r.serial and r.state != "openable" else None
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        out.append(r)
    return out


def discover(servers=None, local=True, zeroconf=False, timeout=2.0, virtual=False, errors=None, quiet=False) -> list:
    """The radios attached here and on servers, as `Radio`s (each with the `target` `pysdrlib.open` takes):

        for r in pysdrlib.discover(servers=["radiohost", "10.0.0.5:5556"]):
            print(r.label, r.target, r.state, r.controlled, r.antennas)

    servers: addresses (see `endpoint`), or a string of them; None: $PYSDRLIB_SERVERS. Asked at once, each given
    `timeout` seconds; one that doesn't answer is left out (and, when `errors` is a list, (server, exception) is
    added to it; with no pyzmq, one for each, and the radios attached here are listed). A server named twice by its different addresses is asked once, and a radio a second server reaches (a
    relay's, say) is listed once, by the first. local: list the radios attached here (`pysdrlib.find`; `virtual` adds simulated ones).
    zeroconf: also the servers announcing themselves on the local network (needs zeroconf); one speaking another
    protocol version is left out, and in `errors` as an err.ProtocolError. quiet: what the vendor
    libraries print while looking is logged at debug level, not written to stderr (`devices.stderr_to_log`)"""
    if quiet:
        from .devices import stderr_to_log
        with stderr_to_log():
            return discover(servers, local, zeroconf, timeout, virtual, errors)
    addresses = _servers(servers)
    if zeroconf:
        from .remote import discovery
        skipped = []   # (announced, and speaking another protocol)
        for s in discovery.discover(timeout, errors=skipped):
            addresses.append(endpoint(s["address"]))
        for server, why in skipped:
            server = endpoint(server)
            if server not in addresses:   # (one named too is asked below, and says so itself)
                _log.info("discover: %s: %s", server, why)
                if errors is not None:
                    errors.append((server, why))
    addresses = distinct_servers(addresses)   # once each, in order
    found = _local(virtual) if local else []
    if not addresses:
        return found
    try:
        import zmq  # noqa: F401
    except ImportError as exc:
        missing = ImportError("asking servers needs pyzmq: pip install pysdrlib[remote]")
        missing.__cause__ = exc
        if errors is None:
            raise missing from exc
        errors.extend((server, missing) for server in addresses)   # (the radios of this machine are still listed)
        return found
    seen = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(addresses))) as pool:
        jobs = [(s, pool.submit(_remote, s, timeout)) for s in addresses]
        for server, job in jobs:
            try:
                found.extend(_unseen(job.result(), seen))
            except Exception as exc:
                _log.info("discover: %s: %s: %s", server, type(exc).__name__, exc)
                if errors is not None:
                    errors.append((server, exc))
    return found
