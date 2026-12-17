"""`RemoteDevice`'s connection to its server: opening, closing, reconnecting"""
import socket
import threading
import time
import weakref
import zmq
from .. import err
from ..base import lifetime
from ..base.stream import RxEvent, SETTING_KINDS
from . import protocol
from . import receive
from . import settings
from .control import Channel, hello

_UNREACHABLE = (TimeoutError, err.Lost, zmq.ZMQError, ConnectionError)   # a server that does not answer, or is gone


def _host_of(address: str):
    scheme, _, rest = address.partition("://")
    if scheme != "tcp":
        return None
    return rest.rpartition(":")[0]


class _Connection:
    # --- connection --- #
    def _endpoint(self, ep):
        if "{host}" in ep:
            if self._host is None:
                raise err.ProtocolError(f"server sent a {{host}} endpoint but {self.address} isn't tcp")
            ep = ep.replace("{host}", self._host)
        return ep

    def open(self, *args, **kwargs):
        """Connect to the server. For a device type: opens it on the server (args/kwargs go to the device's `open`)"""
        if self.state["open"]:
            self.log.warning("Device is already open!")
            return
        self.type, self.id = self._target
        if self._ddc is not None:
            if self.id is not None:
                raise ValueError("ddc= is for a device this client opens: an attached one has its own (set_setting('ddc', ...))")
            kwargs = {**kwargs, "ddc": self._ddc}
        self._open_args = (args, kwargs)
        self.capabilities = None
        self._added = False
        self._gen, self._closing = None, False
        self._arrival.reconnected()
        self._changes_seen.clear()   # (another device numbers its changes from the start again)
        self._drop_received()
        self._c2 = Channel(self.address, self.timeout)
        try:
            info = hello(self._c2, self.address)
            lease, self.server_version = info["lease"], info["pysdrlib"]
            if self.id is None:
                res = self._c2.request(protocol.Op.OPEN, wait=max(self._c2.timeout, settings.client.OPEN_TIMEOUT),
                                       type=self.type, args=list(args), kwargs=kwargs,
                                       init_args=self._init[0], init_kwargs=self._init[1], wire=self._wire,
                                       program=self.program, **self._choice)
                self.token = res["token"]
                self._added = res["added"]
                self.id = res["device"]
                self.type = res["type"]
                self.granted = res["granted"]
            else:
                if args or kwargs:
                    raise ValueError("an attached device is already open; open() takes no arguments")
                res = self._c2.request(protocol.Op.ATTACH, device=self.id, program=self.program)
            self._endpoints = res["endpoints"]
            self._connect(res["endpoints"])
            self.capabilities = self._ctrl.request(protocol.Op.CAPABILITIES)
            self._subscribe()
            self._state["open"] = True
            lifetime.opened(self)
            self.refresh()
        except BaseException:
            if self.token and self._added:   # opened for us: don't leave it running with nobody to close it
                try:
                    self._c2.request(protocol.Op.CLOSE, device=self.id, token=self.token)
                except Exception as e:
                    self.log.warning("could not close %s after failing to connect to it: %s", self.id, e)
            self._teardown()
            self._state.update(open=False, rx=False, tx=False)
            self.type, self.id = self._target
            raise
        if self.token:
            self._start_heartbeat(lease)

    def open_rx_tap(self, offset=0.0, rate=None, channel=0, buffer=None):
        """Another receive channel from this radio, made on the server: a DDC of its own `offset` Hz from the frequency the
        radio is tuned to, at `rate`, hosted as a device of its own (`RxTap`'s `read`, `offset`, `freq`, ...; `.device` is
        the `RemoteDevice` behind it: `RxMeta`, `read_into`, shared memory on this machine). Needs control of this radio,
        and one with a software DDC. Start the radio's stream too: the tap carries what it receives. `buffer` is ignored
        (the server sizes the tap's queue)"""
        self._ensure_open("open_rx_tap")
        if not self.token:
            raise err.NotController("open_rx_tap needs control of the device: claim() it first")
        res = self._c2.request(protocol.Op.OPEN_TAP, wait=max(self._c2.timeout, settings.client.OPEN_TIMEOUT), device=self.id,
                               token=self.token, offset=float(offset), rate=None if rate is None else float(rate),
                               channel=int(channel), program=self.program)
        from .client import RemoteDevice, RemoteTap   # (it is made of this module)
        dev = RemoteDevice(self.address, id=res["device"], timeout=self.timeout, transport=self.transport, program=self.program)
        try:
            dev.open()   # (attached: the controller's token is the one the server made for this client)
            dev.token, dev._claimed, dev._added = res["token"], True, True   # (so closing it closes the tap there)
            dev._connect_tx()
            dev._start_heartbeat(res["lease"])
            dev.start_rx()
        except BaseException:
            try:
                self._c2.request(protocol.Op.CLOSE, device=res["device"], token=res["token"])
            except Exception as e:
                self.log.warning("could not close %s after failing to connect to it: %s", res["device"], e)
            if dev.state["open"]:
                dev.detach()
            raise
        return RemoteTap(dev)

    def _connect(self, endpoints):
        self._ctrl = Channel(self._endpoint(endpoints["ctrl"]), self.timeout)
        self._sub = zmq.Context.instance().socket(zmq.SUB)
        self._sub.setsockopt(zmq.LINGER, 0)
        self._sub.setsockopt(zmq.RCVHWM, protocol.RX_RECV_BLOCKS)
        self._sub.connect(self._endpoint(endpoints["rx"]))
        self._connect_tx()

    def _connect_tx(self):
        """The socket the controller sends the samples it transmits on (made once there is a token, so also after `claim`)"""
        if self.token and self._tx is None and self._endpoints:   # only the controller transmits
            self._tx = zmq.Context.instance().socket(zmq.PUSH)
            self._tx.setsockopt(zmq.LINGER, 0)
            self._tx.setsockopt(zmq.SNDHWM, protocol.TX_SEND_BLOCKS)
            self._tx.connect(self._endpoint(self._endpoints["tx"]))

    def _subscribe(self):
        """Choose how samples arrive and subscribe to it: the notices of the server's shared-memory rings, or the blocks"""
        caps = self.capabilities
        local = (self._host is None or self._host in ("127.0.0.1", "localhost", "::1")
                 or caps.get("shm_host") == socket.gethostname())
        if self.transport == "shm" and not (caps.get("shm") and local):
            raise err.NotSupported(f"the server at {self.address} offers no shared memory to this machine")
        ring = self.transport != "zmq" and bool(caps.get("shm")) and local
        self._use(receive.RingReceiver if ring else receive.SocketReceiver)
        self._sub.setsockopt(zmq.SUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))

    def _use(self, kind):
        """Receive with a `receive` class from here on"""
        old, self._receiver = self._receiver, kind(self._arrival, self._stream_restarted)
        self._receiver.from_start = old.from_start
        old.close()

    def _use_sockets(self, why):
        """Shared memory isn't available after all (the server is elsewhere, or could not make a segment): take blocks
        over the socket instead"""
        if self._receiver.kind != "shm":
            return
        if self.transport == "shm":
            raise err.NotSupported(f"shared memory: {why}")
        self.log.info("using the socket for samples (%s)", why)
        self._sub.setsockopt(zmq.UNSUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))
        self._use(receive.SocketReceiver)
        self._sub.setsockopt(zmq.SUBSCRIBE, self._receiver.topic(self.id, self._rx_wire))

    def close(self):
        """Disconnect. A device this client put on the server (by opening a type) is closed there, if this client still
        controls it. Any other stays hosted: control of it is given up, which stops what it had running"""
        self._ensure_open("close")
        if not self._added:
            return self.detach()
        if not self.token:   # (released since: control is taken back, to close what this client put there)
            try:
                self.claim()
            except (err.Busy, err.NotController) as e:   # (somebody else has it now: it is theirs)
                self.log.warning("%s was not closed on the server: %s", self.id, e)
                return self.detach()
            except _UNREACHABLE as e:   # (the server is gone: nothing there to close)
                self.log.warning("%s was not closed on the server: %s", self.id, e)
                return self.detach()
        try:
            # (given up first, as in `release`: a heartbeat answered while the server closes must not read as control lost)
            token, self.token = self.token, None
            if token:
                try:
                    self._c2.request(protocol.Op.CLOSE, device=self.id, token=token)
                except err.NoDevice as e:   # gone already (a tap goes with its radio)
                    self.log.debug("%s was not closed on the server: %s", self.id, e)
                except err.NotController as e:   # it isn't ours to close any more
                    self.log.warning("%s was not closed on the server: %s", self.id, e)
                except _UNREACHABLE as e:   # the server is gone, and the device with it: a device that is gone still closes
                    self.log.warning("%s was not closed on the server: %s", self.id, e)
        finally:
            self._teardown()
            self._state.update(open=False, rx=False, tx=False)

    def detach(self):
        """Disconnect without closing the hosted device (`close` closes one this client put there). A controller
        gives up control first, which stops what it had running, as `release` does. The server closes a device a client opened
        once nobody is left on it for its lease"""
        self._ensure_open("detach")
        try:
            if self.token:
                try:
                    self.release()
                except _UNREACHABLE as e:   # (the server is gone: control of nothing to give up)
                    self.log.warning("%s: control was not given up on the server: %s", self.id, e)
        finally:
            self._teardown()
            self._state.update(open=False, rx=False, tx=False)

    def on_event(self, callback, kinds=None):
        """`Device.on_event`, and for the setting kinds also what the server says of controls set while nothing receives (by any
        client: the controller's `set_*`), which no stream carries: heard in a thread of its own, started with the first listener
        (a callback is called in it). A viewer that is reading hears them in the blocks it reads, and not twice: the thread stays
        quiet for `settings.client.NEWS_QUIET` after a read; one that is not reading hears them from the thread, whether the
        controller is streaming or not"""
        super().on_event(callback, kinds)
        if self._news is None and self._state["open"] and (kinds is None or set(kinds) & SETTING_KINDS):
            self._news_start()
        return callback

    def _announce(self, metas):
        self._read_at = time.monotonic()
        super()._announce(metas)

    def _news_start(self):
        """Listen to the server's news topic on a socket of this thread's own (one is not shared between threads)"""
        if self._endpoints is None:
            return
        self._news_stop = stop = threading.Event()
        topic = protocol.NEWS_PREFIX + self.id.encode()
        sock = zmq.Context.instance().socket(zmq.SUB)
        sock.setsockopt(zmq.LINGER, 0)
        sock.connect(self._endpoint(self._endpoints["rx"]))
        sock.setsockopt(zmq.SUBSCRIBE, topic)

        def run():
            try:
                while not stop.is_set():
                    if not sock.poll(int(settings.client.NEWS_POLL * 1000)):
                        continue
                    _, payload = sock.recv_multipart()
                    if time.monotonic() - self._read_at < settings.client.NEWS_QUIET:
                        continue   # (a program that reads hears what changed in its blocks: not twice)
                    for kind, value, channel in protocol.unpack_news(payload):
                        self._emit(RxEvent(kind, channel, 0, value=value, time=time.monotonic()))
            except Exception:
                if not stop.is_set():
                    self.log.exception("%s: the server's news ended", self.id)
            finally:
                sock.close(0)
        self._news = threading.Thread(target=run, name=f"pysdrlib-{self.id}-news", daemon=True)
        self._news.start()

    def _news_end(self):
        self._news_stop.set()
        if self._news is not None and self._news is not threading.current_thread():
            self._news.join(2 * settings.client.NEWS_POLL + 1)
        self._news = None

    def _teardown(self):
        self._news_end()
        lifetime.closed(self)
        self._closing = True   # a read under way on another thread stops, and lets go of the receive state
        self._beat_stop.set()
        if self._beat is not None:
            self._beat.join()
            self._beat = None
        for name in ("_ctrl", "_c2"):
            ch = getattr(self, name)
            if ch is not None:
                ch.close()
                setattr(self, name, None)
        with self._rx_lock:   # closing a ring another thread is reading would crash
            self._receiver.close()
            if self._sub is not None:
                self._sub.close(0)
                self._sub = None
        self._txstate.restart()   # a `write` under way on another thread ends
        self._close_tx()
        self.token = None
        self._remote_caps = None

    def _start_heartbeat(self, lease):
        if not lease or lease <= 0:
            return
        stop = self._beat_stop = threading.Event()   # (its own: an older heartbeat must stay stopped)
        # Weakly: a device dropped without `close` must stop saying it is there, so the server frees the radio
        def beat(ref=weakref.ref(self), period=lease / 3, address=self.address, timeout=self.timeout, log=self.log):
            ch = Channel(address, timeout)
            failing = None   # (time.monotonic() the heartbeats began to fail: said once, and again when they get through)
            try:
                while not stop.wait(period):
                    dev = ref()
                    if dev is None:
                        break
                    token, dev_id = dev.token, dev.id
                    dev = None      # not held while the server answers, or between pings
                    if token is None:
                        break
                    try:
                        ch.request(protocol.Op.PING, device=dev_id, token=token)
                    except (err.NotController, err.NoDevice) as e:
                        dev = ref()
                        if dev is not None:
                            dev._lost_control(token, e)
                        break
                    except Exception as e:
                        if failing is None:
                            failing = time.monotonic()
                            log.warning("%s: the server doesn't answer heartbeats (%s); still trying", dev_id, e)
                        else:
                            log.debug("heartbeat failed: %s", e)
                    else:
                        if failing is not None:
                            log.info("%s: the server answers again, after %.0f s", dev_id, time.monotonic() - failing)
                            failing = None
            finally:
                ch.close()
        self._beat = threading.Thread(target=beat, name="pysdrlib-heartbeat", daemon=True)
        self._beat.start()

    def _close_tx(self):
        with self._tx_lock:
            if self._tx is not None:
                self._tx.close(0)
                self._tx = None
