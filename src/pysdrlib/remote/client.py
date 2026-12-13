"""pysdrlib client: use a device hosted by a pysdrlib server like a local one.

    sdr = pysdrlib.device("remote", "tcp://host:5555", "hackrf")   # a device type: this client controls it
    sdr.open()
    sdr.initialize(freq=100e6, rate=10e6)
    sdr.start_rx()
    samples = sdr.get_samples()

    view = pysdrlib.device("remote", "tcp://host:5555", id="hackrf-0")  # an already hosted device: a viewer
    view.open()                       # can read samples and `get_*`; view.claim() to take control if it is free

`RemoteDevice` is a `Device`, so code written for a local device works unchanged. Any other public
method of the hosted device (e.g. its per-stage gain setters) is reachable by name too.
"""
import inspect
import threading


from .. import err
from .. import logger
from ..base.device import Device
from .. import choose, targets
from . import protocol
from . import receive
from . import settings
from ._client_connection import _Connection, _host_of
from ._client_calls import _Calls
from ._client_samples import _Samples


class RemoteDevice(_Connection, _Calls, _Samples, Device):
    NAME = "pysdrlib Remote Device"

    def __init__(self, address: str, device=None, *, id=None, timeout=None, init_args=(), init_kwargs=None, wire=None, tx_wire="native",
                 rx_wire=None, transport="auto", program=None, serial=None, label=None, need=None, want=None, pick=None, reconnect=False,
                 ddc=None):
        """
        address: the server, as "host", "host:port" or its C2 endpoint ("tcp://host:5555")
        device: device type to open on the server (this client becomes its controller)
        id: id of an already hosted device to attach to (as a viewer) instead
        program: the name of the program you are running (default: the script's name): the server requires one, shows it in `list` and its log, so others can tell who
              has a radio
        serial, label: which unit to open: the serial number, or part of the label (`pysdrlib client ADDRESS list` shows both).
              With these, `device` may be left out to take a unit of any driver.
        need, want: what the program needs (a radio that cannot is not used) and would like: dicts with `freq` (Hz, or a
              (low, high) pair), `rate`, `bandwidth`, `channels`, `tx`. The server opens the best radio that meets `need`
              (or takes over a free hosted one); `granted` says what it can do nearest to `want` and `need`.
        pick: the `key` of one of `Client.candidates`: open that radio and no other (`err.Busy` if it has been taken since).
        init_args/init_kwargs: passed to the device type's constructor on the server
        ddc: False to open it without the software DDC (`NativeDevice.ddc`); a device already hosted has its own (`set_setting`)
        wire: RX wire format to request when opening a device type (default: the server's, normally the
              device's native layout). See `set_wire`.
        tx_wire: wire format the TX stream is sent in: "native" (the device's own layout, lossless: the device
              quantises to it anyway, and it is several times smaller than complex64), "cf32", "ci8", ...
              See `set_tx_wire`.
        rx_wire: the format this client receives blocks over the socket in, whatever the device's (None: the device's
              wire format, `set_wire`). A viewer may choose one too: the server encodes each format in use once. See
              `set_rx_wire`.
        transport: how samples reach this client. "auto": from shared memory when the server is on this machine and
              offers it (any number of clients then read one copy, each at its own pace), else over the socket; "zmq":
              always over the socket; "shm": shared memory, or `err.NotSupported`.
        reconnect: when the server is lost (restarted, or unreachable past a read's stall check), open the same target
              again, put back the settings this client made (`initialize`, `set_*`, the wire format), and start
              receiving again if it was: a read goes on with the new stream, whose first block has an Event "reconnect"
              (its value: the seconds it took). Tried for `settings.client.RECONNECT_SECONDS`, then `err.Lost` as
              without it. A viewer (`id`) attaches again, and claims control again if it had it.
        """
        choosing = any(v is not None for v in (serial, label, need, want, pick))
        if id is not None and (device is not None or choosing):
            raise ValueError("`id` attaches to a hosted device: it takes no `device`, `serial`, `label`, `need` or `want`")
        if id is None and device is None and not choosing:
            raise ValueError("give one of `device` (a type to open), `id` (a hosted device), or `serial`/`label`/`need`/`want` to choose a radio")
        self.program = program or protocol.default_program()
        self.granted = None         # what the radio the server chose can do nearest to `want` (see `need`, `want`)
        self._choice = {k: v for k, v in (("serial", serial), ("label", label), ("need", choose.normalize(need, "need") or None),
                                          ("want", choose.normalize(want, "want") or None), ("pick", pick)) if v is not None}
        self.log = logger.new(f"device.{type(self).__name__}")
        self.device = None

        self.address = address = targets.endpoint(address)
        self.timeout = settings.control.TIMEOUT if timeout is None else timeout
        self.type = device
        self.id = id
        self._target = (device, id)   # what each `open` connects to (a closed device opens the same way again)
        self.token = None
        self._added = False         # this client put the device on the server: `close` removes it
        self.capabilities = None
        self.server_version = None  # the server's pysdrlib (its hello)
        self._old_find_gain = False  # its find_gain takes no near= (older than it)
        self._ddc = ddc
        self._init = (list(init_args), dict(init_kwargs or {}))
        self._wire = wire
        protocol.wire_format(tx_wire) if tx_wire != "native" else None    # validate now
        self.tx_wire = tx_wire      # format of the TX stream we send ("native": the device's own layout)
        self.wire = None            # format of the RX stream, e.g. "ci8" (see `refresh`)
        if rx_wire is not None:
            protocol.wire_format(rx_wire)   # validate now
        self._rx_wire = rx_wire     # the format this client's blocks come in (None: the device's, `wire`)
        if transport not in ("auto", "zmq", "shm"):
            raise ValueError(f"transport is 'auto', 'zmq' or 'shm', not {transport!r}")
        self.transport = transport
        self._endpoints = None      # the sockets the server handed out (kept for a later claim)
        self._rx_lock = threading.RLock()   # guards the receive state below (see `_rx_synced`)
        self._arrival = receive.Arrival()   # what has come from the server, however samples arrive
        self._receiver = receive.SocketReceiver(self._arrival, self._stream_restarted)   # (see `_subscribe`)
        self._streams = 0           # counts the streams seen to start (a relay's server follows it)
        self._gen = None            # the server's number of the stream being received (None: it has not said)
        self._closing = False       # `_teardown` is under way: no more reads
        self._host = _host_of(address)
        self._c2 = None
        self._ctrl = None
        self._sub = None
        self._changes_seen = set()  # `seq` of the stream changes applied (see `_apply_change`)
        self._server_settle = None  # the settling, as the server counts it
        self._overload_counts, self._overload_seen = {}, {}   # the converter's full-scale counts (`take_rx_overload`)
        self._overload_live = set()   # the channels whose last counts sent had new ones at full scale
        self._idle_since = None     # time.monotonic() a read first found nothing, with no block yet (see `_rx_idle`)
        self._probed = 0.0          # time.monotonic() the server was last asked how the device is
        self.stall_timeout = settings.client.STALL_TIMEOUT   # seconds without samples before `read` asks the server why; None: never
        self._tx = None             # PUSH socket for TX blocks (the controller's)
        self._tx_lock = threading.Lock()   # a ZeroMQ socket is not closed under a thread that is sending on it
        self._aligning = threading.local()   # this thread's multi-channel read: the stream it is lining up (see `_read_aligned`)
        self._tx_seq = 0
        self._tx_from = 0     # (`_tx_seq` as the transmit stream started)
        self._beat = None
        self._beat_stop = threading.Event()
        self._read_at = -1e9        # when a read last announced what its blocks carried (the news says nothing then: they do)
        self._news = None           # the thread that says the server's controls set while no stream carries them (`_news_start`)
        self._news_stop = threading.Event()
        self._init_generic()   # (frequency and rate: unknown until the server says)
        self._remote_caps = None
        self.reconnect = bool(reconnect)
        self._replay = {}           # (method, channel, stage): (args, kwargs) of the settings made, to make again (`reconnect`)
        self._open_args = ((), {})  # what `open` was given (`reconnect` opens the same way)
        self._claimed = False       # control was taken with `claim` (an attached device's: `reconnect` claims it again)

    def __str__(self):
        return f"{type(self).__name__}({self.id}@{self.address}): {self.state}"

    @property
    def label(self) -> str:
        """What to call this radio to a person: its description, or the driver and serial, and the server it is on and its id there"""
        return f"{Device.label.fget(self)} ({self.id}) on {targets.short(self.address)}"

    @property
    def dropped_blocks(self):
        """RX blocks lost between server and here (detected by sequence number)"""
        return self._arrival.dropped_blocks

    @property
    def is_controller(self):
        return self.token is not None

    @property
    def attached(self):
        """Whether this was made for a device the server hosted already (by its `id`)"""
        return self._target[1] is not None

    @property
    def heard_tuning(self) -> tuple:
        """(frequency, sample rate) of receive channel 0 as the server last said (no request: see `refresh`)"""
        return self._rx_freq, self._rx_rate


def _forwarder(name):
    def method(self, *args, **kwargs):
        return self._call(name, *args, **kwargs)
    method.__name__ = name
    method.__doc__ = getattr(Device, name).__doc__
    method.__signature__ = inspect.signature(getattr(Device, name))   # (a relay's server reads `find_gain`'s)
    return method

# The methods a server runs for a client (`protocol.REMOTE_METHODS`, against the hosted driver: its caps, gain split,
# state) are forwarded, except those that only read `caps` (fetched once per connection) or are the client's own above
_LOCAL = frozenset({"get_tx_stats", "get_caps", "settings", "clock_sources",
                    "rx_gain_stages", "tx_gain_stages", "rx_gain_modes", "tx_gain_modes", "rx_antennas", "tx_antennas"})
_OWN = {name for cls in RemoteDevice.__mro__[:RemoteDevice.__mro__.index(Device)] for name in vars(cls)}
for _name in sorted(protocol.REMOTE_METHODS - _LOCAL - _OWN):
    setattr(RemoteDevice, _name, _forwarder(_name))
del _name


class RemoteTap:
    """A tap hosted by a server (`RemoteDevice.open_rx_tap`), with the surface of `pysdrlib.base.tap.RxTap`. `device` is the
    `RemoteDevice` that receives it"""

    def __init__(self, device):
        self.device = device

    @property
    def rate(self) -> float:
        """The tap's sample rate [Hz]"""
        return self.device.get_rx_sample_rate()

    @property
    def offset(self) -> float:
        """Where the tap is centred, from the frequency the radio is tuned to [Hz]. Settable, at once"""
        return self.device.get_rx_offset()
    @offset.setter
    def offset(self, hz):
        limit = self.offset_limit
        if abs(float(hz)) > limit + 1e-6:   # (as `RxTap`: the server would clamp it, and the warning stays there)
            raise err.InvalidValue(f"offset {float(hz):,.0f} Hz is more than this tap can be from the radio's centre, ±{limit:,.0f}")
        self.device.set_rx_offset(hz)

    @property
    def offset_limit(self) -> float:
        """The most the offset may be [Hz]"""
        return self.device.get_rx_offset_range()[1]

    @property
    def freq(self) -> float:
        """The tap's centre frequency [Hz]: the radio's plus the offset (as of the last change heard)"""
        return self.device.get_rx_freq()

    def read(self, count, timeout=None):
        """Exactly `count` samples (complex64); `err.Timeout` if they don't come in `timeout` seconds"""
        return self.device.read(int(count), timeout=timeout)

    def get_samples(self):
        """Whatever has arrived (complex64)"""
        return self.device.get_samples()

    def flush(self):
        """Discard what is queued"""
        return self.device.flush()

    @property
    def stats(self):
        """What this client has received of the tap (`StreamStats`)"""
        return self.device.stats

    def close(self):
        """End the tap, on the server too (the radio goes on)"""
        if self.device.state["open"]:
            self.device.close()

    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.close()
