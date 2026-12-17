"""A device of another server hosted here (`Server.relay`): the one place a server uses the client"""
import socket
import threading

from .. import err
from ..base import caps as _caps
from . import protocol
from .client import RemoteDevice
from .worker import DeviceWorker, Sockets


def connect(address, device=None, open=None, control="auto", timeout=5.0, transport="auto") -> RemoteDevice:
    """The upstream of a relay: attached to `device`, or the type `open` opened there (see `Server.relay`)"""
    upstream = RemoteDevice(address, open, id=device, timeout=timeout, transport=transport, program="pysdrlib relay")
    upstream.open()
    try:
        if open is None and control:
            try:
                upstream.claim()
            except err.Busy:
                if control is True:
                    raise
    except BaseException:
        disconnect(upstream, owns=False)
        raise
    return upstream

def disconnect(upstream: RemoteDevice, owns: bool):
    """Let go of an upstream: owns: the relay opened the far device, so it is closed there"""
    if owns:
        upstream.close()
    else:
        upstream.detach()   # give control back; the far device carries on


class RelayWorker(DeviceWorker):
    """A device hosted by another server, hosted here: a relay

    Programs on this machine connect here instead of to the far server, and the far server sees one client however many
    there are. The samples cross the network once and reach every local program through shared memory. Control passes
    through to the far device when this relay controls it (`Server.relay` takes control if it is free).

    The upstream is a `RemoteDevice`. A thread follows its state (a stream started by someone else upstream starts the
    relay's too), and `lost` is set when the far server stops answering.
    """
    WATCH = 0.25      # seconds between looks at the far device's state
    LOST_AFTER = 2    # failed looks (each up to the upstream's timeout) before it is given up for lost

    def __init__(self, net: Sockets, dev_id: str, upstream: RemoteDevice, owns: bool, shm=True, shm_samples=None, allow_tx=False):
        self.upstream = upstream
        self._owns = owns                   # the relay opened the far device: closing the relay closes it
        self.lost = threading.Event()
        self._far = status = upstream.refresh()   # the far device's status, as its server last said
        native = (upstream.capabilities or {}).get("native_wire")
        try:
            protocol.wire_format(native)    # the far device's own layout is the best one to pass on: lossless and compact
        except ValueError:
            native = "cf32"
        super().__init__(net, dev_id, status["type"], upstream, native, shm, shm_samples, allow_tx)
        if upstream.state.get("rx"):
            self.streaming.set()
        watcher = threading.Thread(target=self._watch_loop, name=f"pysdrlib-{dev_id}-watch", daemon=True)
        self._threads.append(watcher)
        watcher.start()

    def serial(self):
        """The far radio's serial number, as its server said"""
        return self._far["serial"]

    def _receiving(self):
        self.upstream.refresh()   # someone else may have started or stopped it since the watcher looked
        return super()._receiving()

    def _capabilities(self):
        caps = dict(self.upstream.capabilities)   # the far device's name, methods, wire; the sockets are this relay's own
        caps.update(id=self.id, endpoints=self.endpoints, shm=self.shm_enabled, shm_host=socket.gethostname(),
                    relay={"address": self.upstream.address, "device": self.upstream.id})
        caps["can_transmit"] = self.allow_tx and caps.get("can_transmit", False)
        return caps

    def _call(self, msg, token):
        result = super()._call(msg, token)
        if msg.get("method") == "get_caps" and not self.allow_tx:
            result = _caps.without_tx(_caps.from_json(result)).json()
        return result

    def metrics(self):
        m = super().metrics()
        m["upstream"] = {"address": self.upstream.address, "id": self.upstream.id,
                         "dropped_blocks": self.upstream.dropped_blocks}   # lost between the far server and here
        return m

    def _now(self):
        """The far device's state as this relay last heard it (every forwarded call, and the watcher, refresh it)"""
        up = self.upstream
        freq, rate = up.heard_tuning
        return {"state": dict(up.state), "freq": freq, "rate": rate,
                "rx_channels": list(up.rx_channels), "tx_channels": list(up.tx_channels)}

    def _look(self):
        return {"name": self.upstream.capabilities["name"], **self._now(), "serial": self.serial(),
                "chains": self._far["chains"], "description": self._far["description"],
                **({"tx": self._far["tx"]} if "tx" in self._far else {})}, False

    def status(self):
        out = super().status()
        out["lost"] = self.lost.is_set()
        # what is wrong with the far end is what is wrong here: a local client waiting for samples asks, and raises
        if self.lost.is_set():
            out["health"] = protocol.Health.LOST
        elif self._far["health"] != protocol.Health.OK:
            out["health"] = self._far["health"]
        return out

    def _rate(self):
        return self.upstream.heard_tuning[1] or 1e6

    def release(self, wait=True):
        if self.upstream.token:   # we control the far device, so a local controller leaving stops it as it would anywhere
            return super().release(wait)
        self._forget_controller()   # a viewer relay can't stop the far device

    def _watch_loop(self):
        """Follow the far device: its state, and whether it still answers"""
        failed, was_rx = 0, bool(self.upstream.state.get("rx"))
        while not self._stop.wait(self.WATCH):
            try:
                with self.lock:
                    self._far = self.upstream.refresh()
                failed = 0
            except Exception as exc:
                failed += 1
                if failed >= self.LOST_AFTER and not self.lost.is_set():
                    self.log.error("%s: the far server stopped answering (%s)", self.id, exc)
                    self.lost.set()
                    self.streaming.clear()
                continue
            rx = bool(self.upstream.state.get("rx"))
            if rx:
                self.streaming.set()
            elif was_rx:
                self.streaming.clear()
                self.publisher.end_streams()
            was_rx = rx

    def _close_device(self):
        if self.upstream.state["open"]:
            disconnect(self.upstream, self._owns)
