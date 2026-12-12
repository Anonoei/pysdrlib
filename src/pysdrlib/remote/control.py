"""A server's request/reply sockets from the client's side, and `Client`, which asks a server what it has"""
import threading
import time

import zmq

from .. import err, targets
from ..base import caps as _caps
from . import protocol
from . import settings


class Channel:
    """Request/reply over a DEALER socket. Thread-safe: one request at a time."""
    def __init__(self, endpoint: str, timeout: float):
        self.endpoint = endpoint
        self.timeout = timeout
        self.sock = zmq.Context.instance().socket(zmq.DEALER)
        self.sock.setsockopt(zmq.LINGER, 0)
        self.sock.connect(endpoint)
        self._id = 0
        self._lock = threading.Lock()

    def request(self, op, **fields):
        return self.exchange(op, **fields).get("result")

    def exchange(self, op, wait=None, **fields) -> dict:
        """`request`, returning the whole reply (its `result`, and the `stream` change a call made). wait: seconds to
        wait for it (default: the channel's timeout)"""
        with self._lock:
            if self.sock.closed:
                raise err.NotOpen(f"the connection to {self.endpoint} is closed")
            self._id += 1
            req_id = self._id
            wait = self.timeout if wait is None else wait
            deadline = time.monotonic() + wait
            try:   # (a send with no peer to take it blocks without limit: it waits for one, within `wait`, like the reply)
                if not self.sock.poll(int(wait * 1000) + 1, zmq.POLLOUT):
                    raise zmq.Again()
                self.sock.send(protocol.pack({"id": req_id, "op": op, **fields}), zmq.NOBLOCK)
            except zmq.Again:
                raise TimeoutError(f"no connection to {self.endpoint} to send `{op}` within {wait}s") from None
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not self.sock.poll(int(left * 1000) + 1):
                    raise TimeoutError(f"no reply from {self.endpoint} to `{op}` within {wait}s")
                msg = protocol.printable(protocol.unpack(self.sock.recv()))
                if msg.get("id") == req_id:  # drop late replies to timed out requests
                    break
        if not msg.get("ok"):
            protocol.raise_error(msg.get("error", {}))
        return msg

    def close(self):
        with self._lock:   # a ZeroMQ socket is not closed under a thread that is using it
            self.sock.close(0)


def unreachable(address) -> str:
    """Why a server at `address` (an endpoint) didn't answer, as far as a TCP connection tells: nothing listens there,
    it can't be reached, or something that isn't a pysdrlib server answered ("" for an endpoint that isn't tcp)"""
    import socket
    scheme, _, rest = address.partition("://")
    if scheme != "tcp":
        return ""
    host, _, port = rest.rpartition(":")
    host = host.strip("[]")
    try:
        with socket.create_connection((host, int(port)), timeout=settings.control.PROBE):
            return f"something listens on {host}:{port}, but it didn't answer as a pysdrlib server (another program's port?)"
    except (ConnectionRefusedError, TimeoutError) as e:
        local = host in ("localhost", "127.0.0.1", "::1")
        if isinstance(e, TimeoutError) and not local:
            return f"{host}:{port} can't be reached (no answer): a firewall, or the wrong address"
        # (on this machine a timeout is a refusal too: Windows tries a refused connection again for ~2 s)
        why = f"nothing listens on {host}:{port}: is `pysdrlib server` running there?"
        if not local:
            why += " A server serves only its own machine unless started with --lan (or --bind tcp://0.0.0.0:PORT)"
        return why
    except socket.gaierror as e:
        return f"no host {host!r} ({e.strerror})"
    except OSError as e:
        return f"{host}:{port} can't be reached ({e.strerror or 'no answer'}): a firewall, or the wrong address"


def hello(c2, address):
    """The server's `hello` (its protocol version, lease, device types); `err.ProtocolError` unless it speaks ours.
    TimeoutError says why it may not have answered (`unreachable`)"""
    from .. import __version__
    try:   # a server refuses a version not its own
        info = c2.request(protocol.Op.HELLO, version=protocol.VERSION, pysdrlib=__version__)
    except TimeoutError as e:
        why = unreachable(address)
        raise TimeoutError(f"{e}: {why}" if why else str(e)) from None
    why = protocol.mismatch(protocol.VERSION, __version__, info.get("version"), info.get("pysdrlib"), "server")
    if why:   # (a server refuses another version itself: this is for one that doesn't speak it at all)
        raise err.ProtocolError(f"{address}: {why}")
    return info


class Client:
    """Talks to a server's C2 socket: discovery. Use `RemoteDevice` to work with a device."""
    def __init__(self, address: str, timeout=None):
        """address: the server, as "host", "host:port" or an endpoint ("tcp://host:5555")"""
        self.address = address = targets.endpoint(address)
        self._c2 = Channel(address, settings.control.TIMEOUT if timeout is None else timeout)
        self.info = hello(self._c2, address)

    def types(self):
        """Device types the server can open"""
        return self.info["types"]

    def openable(self):
        """The device types to offer as a choice: those that open with no radio attached"""
        return protocol.openable(self.info)

    def listing(self) -> dict:
        """All of the server's `list` reply: `types`, `devices` (what it hosts) and `available` (see `available`)"""
        return self._c2.request(protocol.Op.LIST)

    def list(self):
        """Devices the server currently hosts"""
        return self.listing()["devices"]

    def available(self):
        """Radios attached to the server's machine as of its last scan: dicts with `driver`, `label`, `serial`, `index` and
        `hosted` (the id of the device that has it open, or None)"""
        return self.listing()["available"]

    def metrics(self, device=None):
        """What the server's devices (or the one with id `device`) have passed since hosted: see `Server.metrics`"""
        return self._c2.request(protocol.Op.METRICS, device=device)

    def caps(self, device):
        """The `Capabilities` of a device the server hosts (by id), or of a type it can open, without opening anything
        (see `pysdrlib.capabilities`)"""
        return _caps.from_json(self._c2.request(protocol.Op.CAPS, device=device))

    def candidates(self, device=None, serial=None, label=None, need=None, want=None):
        """The server's radios that fit the request, best first, without opening any (see `Server.candidates`); raises
        `err.NoDevice` saying why when none do"""
        return self._c2.request(protocol.Op.CHOOSE, type=device, serial=serial, label=label, need=need, want=want)["candidates"]

    def close(self):
        """Close the connection"""
        self._c2.close()

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()
