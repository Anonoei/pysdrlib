"""Finding servers on the local network with mDNS / DNS-SD (needs `zeroconf`: `pip install pysdrlib[remote]`)

A server started with `advertise=True` (`pysdrlib server --advertise`) announces itself as a `_pysdrlib._tcp` service;
`discover()` lists the ones that answer, and a `Browser` keeps listening, for a program that shows them as they come and
go. The announcement only says where a server is (and its protocol version): ask it what it has with
`Client(address).list()` as usual. mDNS does not cross routers, so a server on another subnet or over a
VPN still has to be given by address.
"""
import ipaddress
import queue
import socket
import threading
import time

from .. import devices
from .. import err, logger
from . import protocol
from . import settings

SERVICE = "_pysdrlib._tcp.local."

class NotAdvertisable(ValueError):
    """The server's endpoint is not one other machines could use (ipc://, loopback, or a host that does not resolve)"""

def _zeroconf():
    try:
        import zeroconf
    except ImportError as e:
        raise err.NotSupported("finding servers needs zeroconf: pip install pysdrlib[remote]") from e
    return zeroconf

def _short_host():
    return socket.gethostname().split(".")[0] or "pysdrlib"

def _interface_addresses():
    """Every IPv4 address of this machine's interfaces, loopback left out"""
    import ifaddr    # comes with zeroconf
    found = []
    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            if isinstance(ip.ip, str) and not ipaddress.ip_address(ip.ip).is_loopback and ip.ip not in found:
                found.append(ip.ip)
    return found

def _local_networks():
    """The IPv4 networks this machine's interfaces are on"""
    import ifaddr
    return [ipaddress.ip_network(f"{ip.ip}/{ip.network_prefix}", strict=False)
            for adapter in ifaddr.get_adapters() for ip in adapter.ips if isinstance(ip.ip, str)]

def _reachable_first(addresses):
    """`addresses` with the ones on a network this machine is on first (a server on several networks announces them all),
    and loopback last: a server never announces one (see `_addresses`), so it is another record's, merged in by the mDNS
    cache for the same host name, and the server need not be listening there"""
    nets = [n for n in _local_networks() if not n.is_loopback]
    def rank(a):
        ip = ipaddress.ip_address(a)
        return (ip.is_loopback, not any(ip in n for n in nets))
    return sorted(addresses, key=rank)

def _addresses(endpoint):
    """-> (addresses to announce, port) for a bound C2 endpoint; NotAdvertisable when nobody else could reach it"""
    scheme, _, rest = endpoint.partition("://")
    if scheme != "tcp":
        raise NotAdvertisable(f"only a tcp server can be advertised, not {endpoint}")
    host, _, port = rest.rpartition(":")
    if host in ("*", "0.0.0.0"):
        addresses = _interface_addresses()
        # A link-local address (169.254...) beside a real one is as a rule an adapter with nothing on it (Windows gives
        # a disconnected one such an address), which a client could pick and never reach
        routable = [a for a in addresses if not ipaddress.ip_address(a).is_link_local
                    and not ipaddress.ip_address(a).is_loopback]
        addresses = routable or addresses
    else:
        try:
            addresses = [socket.gethostbyname(host)]
        except OSError as e:
            raise NotAdvertisable(f"cannot resolve {host!r} to advertise it: {e}") from e
    addresses = [a for a in addresses if not ipaddress.ip_address(a).is_loopback]
    if not addresses:
        raise NotAdvertisable(f"{endpoint} is only reachable from this machine; bind e.g. tcp://0.0.0.0:{port} to advertise it")
    return addresses, int(port)


class Advertiser:
    """Announces a server's C2 endpoint on the local network until `stop`"""
    def __init__(self, endpoint, name=None, kind="server"):
        """endpoint: the bound C2 endpoint (`Server.endpoint`). name: the instance name shown by `discover` (default: the
        host name, with " relay" for a relay; a name already taken gets a number added). kind: "server" or "relay"."""
        zc = _zeroconf()
        self.log = logger.new("remote.discovery")
        self.addresses, self.port = _addresses(endpoint)
        from .. import __version__
        name = (name or (_short_host() + (" relay" if kind == "relay" else ""))).replace(".", "-")
        self.info = zc.ServiceInfo(
            SERVICE, f"{name}.{SERVICE}",
            addresses=[socket.inet_aton(a) for a in self.addresses], port=self.port,
            properties={"proto": str(protocol.VERSION), "ver": __version__, "kind": kind},
            server=f"{_short_host()}.local.")
        self._zc = None

    @property
    def name(self):
        """The instance name in use (it may differ from the one asked for when that was taken)"""
        return self.info.name[:-len(SERVICE) - 1]

    def start(self):
        if self._zc is None:
            zc = _zeroconf()
            self._zc = zc.Zeroconf(interfaces=zc.InterfaceChoice.All, ip_version=zc.IPVersion.V4Only)
            self._zc.register_service(self.info, allow_name_change=True)
            self.log.info("advertising %r on %s port %d", self.name, ", ".join(self.addresses), self.port)
        return self

    def stop(self):
        """Withdraw the announcement (clients see the server go at once) and close"""
        if self._zc is not None:
            try:
                self._zc.unregister_service(self.info)
            finally:
                self._zc.close()
                self._zc = None


class Browser:
    """Listens for servers announcing themselves, until `close`: for a program that shows them as they come and go.
    `discover` listens once, for a given time.

        with Browser() as browser:
            ...
            for s in browser.servers():      # who is there now, without waiting
                print(s["name"], s["address"])

    on_change: called with `servers()` each time one appears, changes or goes, on the browser's own thread (what it
    raises is logged). resolve_timeout: seconds to wait for a server heard of to say where it is.
    check: seconds between tries to connect to each server (None: 5; 0: none are made).

    A server that stops says so, and goes at once. One that vanishes without a word (its power or network gone) would
    stay listed until its announcement ran out, 75 minutes: so one that takes no connection twice in a row is left out
    (about 12 s), until it does again."""
    def __init__(self, on_change=None, resolve_timeout=2.0, check=None):
        zc = _zeroconf()
        self.log = logger.new("remote.discovery")
        self._on_change, self._resolve_ms = on_change, int(resolve_timeout * 1000)
        self._found = {}                 # {service name: what it announced}
        self._misses = {}                # {service name: connections to it that failed in a row}
        self._lock = threading.Lock()
        self._telling = threading.RLock()   # one `on_change` at a time
        self._announced = queue.Queue()  # (service name, whether it went), and None to end
        self._closed = threading.Event()
        self._listener = None
        self._checker = None
        self._zc = zc.Zeroconf(interfaces=zc.InterfaceChoice.All, ip_version=zc.IPVersion.V4Only)
        # (a server is looked up on a thread of ours: zeroconf's, which calls `changed`, can't wait for the answer)
        self._thread = threading.Thread(target=self._resolve, name="pysdrlib-browser", daemon=True)
        self._thread.start()

        def changed(zeroconf, service_type, name, state_change):
            self._announced.put((name, state_change is zc.ServiceStateChange.Removed))
        try:
            self._listener = zc.ServiceBrowser(self._zc, SERVICE, handlers=[changed])
        except BaseException:
            self.close()
            raise
        check = settings.discovery.CHECK if check is None else check
        if check:
            self._checker = threading.Thread(target=self._check, args=(check,), name="pysdrlib-browser-check", daemon=True)
            self._checker.start()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def servers(self, all_versions=False, errors=None, wait=None) -> list[dict]:
        """The servers announcing themselves now, each as `discover` describes one. Those speaking another protocol
        version than this pysdrlib are left out unless `all_versions`; when `errors` is a list, (address,
        err.ProtocolError saying which side to update) is added to it for each left out. wait: seconds to give a browser
        just made to hear the first answers: it returns as soon as one server is heard of and every one heard of has been
        looked up, or after `wait` (the networks that have none, and the first listing of a browser made a moment ago, are
        the reason for it; a browser that has run a while needs none)"""
        from .. import __version__
        if wait:
            self._wait_for_first(float(wait))
        with self._lock:
            records = [self._found[name] for name in sorted(self._found) if self._listed(name)]
        out = []
        for r in records:
            why = None if all_versions else protocol.mismatch(protocol.VERSION, __version__, r["proto"], r["version"], "server")
            if why is None:
                out.append({**r, "addresses": list(r["addresses"])})
            elif errors is not None:
                errors.append((r["address"], err.ProtocolError(why)))
        return out

    def _wait_for_first(self, seconds):
        """Until a server is listed and none heard of is still being looked up, or `seconds` have passed"""
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self._closed.is_set():
            with self._lock:
                heard = any(self._listed(name) for name in self._found)
            if heard and not self._announced.unfinished_tasks:
                return
            time.sleep(0.02)

    def close(self):
        """Stop listening (`servers` keeps what was there)"""
        if self._closed.is_set():
            return
        self._closed.set()
        try:
            self._stop_listening()
        finally:
            self._announced.put(None)
            ours = [t for t in (self._thread, self._checker) if t is not None]
            if threading.current_thread() not in ours:   # (closed by `on_change`, the other thread may be waiting for it)
                for thread in ours:
                    thread.join()
            self._zc.close()

    def _stop_listening(self):
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.cancel()

    def _settle(self):
        """Wait until every server heard of has been looked up"""
        self._announced.join()

    def _resolve(self):
        while True:
            item = self._announced.get()
            try:
                if item is None:
                    return
                if not self._closed.is_set():
                    self._heard(*item)
            except Exception:
                self.log.exception("browsing for servers")
            finally:
                self._announced.task_done()

    def _heard(self, name, gone):
        record = None if gone else self._look_up(name)
        if record is None and not gone:
            return   # (it didn't say: it may yet, as an update)
        with self._lock:
            listed = self._listed(name)
            before = self._found.pop(name, None)
            self._misses.pop(name, None)   # (heard from: it is there)
            if record is not None:
                self._found[name] = record
        if before != record or (record is not None and not listed):
            self._tell()

    def _listed(self, name):
        """Whether `servers` has `name` (call with `_lock` held)"""
        return name in self._found and self._misses.get(name, 0) < settings.discovery.MISSES

    def _tell(self):
        if self._on_change is None:
            return
        try:
            with self._telling:
                if not self._closed.is_set():
                    self._on_change(self.servers())
        except Exception:
            self.log.exception("on_change failed")

    def _check(self, every):
        """Try each server in turn: one that vanished says nothing for itself"""
        while not self._closed.wait(every):
            with self._lock:
                records = list(self._found.items())
            for name, record in records:
                up = any(_answers(a) for a in record["addresses"])
                with self._lock:
                    if self._found.get(name) is not record or self._closed.is_set():
                        continue   # (announced again, or gone, meanwhile)
                    listed = self._listed(name)
                    self._misses[name] = 0 if up else self._misses.get(name, 0) + 1
                    changed = listed != self._listed(name)
                if changed:
                    self._tell()

    def _look_up(self, name):
        """What the service `name` announces, as `discover` describes a server; None when it doesn't say"""
        info = self._zc.get_service_info(SERVICE, name, timeout=self._resolve_ms)
        if info is None or not info.port:
            return None
        props = {k.decode(errors="replace"): (v.decode(errors="replace") if v is not None else None)
                 for k, v in info.properties.items()}
        try:
            proto = int(props.get("proto") or 0)
        except ValueError:
            proto = 0
        addresses = [f"tcp://{a}:{info.port}" for a in _reachable_first(info.parsed_addresses())]
        if not addresses:
            return None
        # (whatever announces itself chose these, and they are printed)
        return {"name": protocol.clean(name[:-len(SERVICE) - 1]), "address": addresses[0], "addresses": addresses,
                "host": protocol.clean((info.server or "").rstrip(".")),
                "kind": protocol.clean(props.get("kind") or "server"), "proto": proto,
                "version": None if props.get("ver") is None else protocol.clean(props.get("ver"))}


def discover(timeout=2.0, all_versions=False, errors=None) -> list[dict]:
    """Servers announcing themselves on the local network, after listening for `timeout` seconds (a `Browser` keeps
    listening).

    Each is a dict: `name`, `address` (a C2 endpoint to give `Client`, or to name in a `pysdrlib.open` target: one on a network this machine
    is on, when there is one), `addresses` (every endpoint it announced, for a server on several networks), `host`, `kind` ("server" or "relay"), `proto` and `version`.
    Servers speaking another protocol version than this pysdrlib are left out unless `all_versions`; when `errors` is a
    list, (address, err.ProtocolError) is added to it for each left out.
    """
    with Browser(resolve_timeout=max(timeout, 0.5), check=0) as browser:
        time.sleep(timeout)
        browser._stop_listening()
        browser._settle()
        return browser.servers(all_versions, errors)


def _answers(address) -> bool:
    """Whether something takes a TCP connection at `address` (a "tcp://host:port" endpoint)"""
    host, _, port = address.partition("://")[2].rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=settings.control.PROBE).close()
    except OSError:
        return False
    return True

def _is_local(address):
    host = address.partition("://")[2].rpartition(":")[0]
    try:
        return ipaddress.ip_address(host).is_loopback or host in _interface_addresses()
    except ValueError:
        return False

_MALFORMED = (KeyError, TypeError, ValueError, AttributeError, IndexError)   # what a reply of the wrong shape raises

def _order(candidate) -> tuple:
    """The sort key of a server's candidate (None: it can only open one). Raises for one that isn't a candidate, which
    would otherwise fail the comparison with other servers', or whoever opens it"""
    if candidate is None:
        return (1,)
    if not all(isinstance(candidate[k], str) for k in ("key", "kind", "label")):
        raise TypeError("a candidate's key, kind and label are text")
    ranks = [float(r) for r in candidate["rank"]]
    if len(ranks) != 4:   # (`choose.rank`)
        raise ValueError(f"a candidate's rank is 4 numbers, not {len(ranks)}")
    return (0, *ranks, candidate["kind"] == "hosted")

def rank(servers, device=None, serial=None, label=None, need=None, want=None, timeout=5.0):
    """Ask each of `servers` (from `discover`) for its radios that fit the request, without opening any.

    -> (choices, hosting, reasons): `choices` every radio that fits on any server, best first (by `choose.rank`, then one
    attached before one a client left open, then one on this machine, which can share samples through shared memory), as
    dicts of its server and the `candidate` (from `Client.candidates`: open it with its `key` as `pick`). A server
    that has no `device` attached but can open one (as a plain `open("address/device")` would), is there
    once with `candidate` None, after the rest; `hosting` the
    servers that host a device whose id is `device`; `reasons` why each other server was left out, as text.
    """
    from .control import Client
    ranked, hosting, reasons = [], [], []
    for i, server in enumerate(servers):
        where = f"{server['address']} ({server['name']})"
        try:
            with Client(server["address"], timeout) as c:
                if device is not None and device in {d["id"] for d in c.list()}:
                    hosting.append(server)
                    continue
                if device is not None and not devices.accepts(device, c.types()):
                    reasons.append(f"{where}: cannot open {device!r}")
                    continue
                choosing = any(v is not None for v in (serial, label, need, want))
                try:
                    offered = c.candidates(device, serial, label, need, want)
                except err.NoDevice:
                    if choosing or device is None:
                        raise
                    offered = [None]    # none of the type attached, but it can open one (a driver that lists no units)
        except err.NoDevice as e:
            reasons.append(f"{where}: {e}")
            continue
        except (err.Error, TimeoutError, OSError) as e:
            reasons.append(f"{where}: {type(e).__name__}: {e}")
            continue
        except _MALFORMED as e:   # one server answering nonsense doesn't end the search of the others
            reasons.append(f"{where}: a malformed reply ({type(e).__name__}: {e})")
            continue
        local = _is_local(server["address"])
        try:
            mine = [(_order(cand), not local, i, j, {**server, "candidate": cand}) for j, cand in enumerate(offered)]
        except _MALFORMED as e:
            reasons.append(f"{where}: a malformed reply ({type(e).__name__}: {e})")
            continue
        ranked += mine
    ranked.sort(key=lambda r: r[:4])
    return [r[4] for r in ranked], hosting, reasons
