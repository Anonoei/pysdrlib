"""pysdrlib remote protocol.

Three kinds of socket, all ZeroMQ:

    C2 (server -> ROUTER, client -> DEALER)      lifecycle: list / open / attach / claim / release / close / ping
    device control (ROUTER <-> DEALER)           one per hosted device: capabilities, state, method calls
    device RX stream (PUB -> SUB)                one per hosted device: sample blocks, every channel the device streams
                                                 (or, for a client on the same host, notices of blocks in shared memory)
    device TX stream (PUSH -> PULL)              one per hosted device: sample blocks to transmit (controller only)

Requests and replies on the C2 and control sockets are single-frame JSON:

    request  {"id": int, "op": str, ...op specific}
    reply    {"id": int, "ok": true,  "result": ...}
             {"id": int, "ok": false, "error": {"type": str, "msg": str, "reason"?: str, "lost"?: int}}
                                                     (reason: err.NoDevice's; lost: err.Dropped's)

Sample blocks are 3 frames: [topic, header, payload]. `topic` is the device id (SUB prefix filter) on the RX stream
and the controller's token on the TX stream, `header` is HEADER (below) and `payload` is `nsamples` interleaved I/Q
samples in the layout the header describes: a `convert.SampleFormat`. The header also says which channel the block is
and the stream index of its first sample (samples since start_rx), so a client keeps channels apart and aligned, and
sees where samples were lost. By default that is the device's own native layout (8-bit for a
HackRF, ...), which is lossless and several times smaller than complex64; clients always hand the
caller complex64. The same goes for the TX stream: the controller sends blocks in the device's native layout
by default (or any other wire format) and the server decodes whatever the header says. The format may change
between blocks (the controller can switch it), so it is read from every header.

A client on the same machine as the server can take the samples from shared memory instead (`pysdrlib.shm.ring`): per streaming
channel the server keeps a ring of complex64 samples in a shared-memory segment that any number of clients read, each at
its own pace. They subscribe to the topic `shm:<device id>` rather than the device id, and get a *notice* for each
block published: 3 frames like a block, with FLAG_SHM in the header (channel, index of the first sample, count) and
the name of the segment as the payload (empty: the server could not make one, so use the other topic). The server
encodes and sends full blocks only while someone subscribes to the device id.

Controls set while no stream carries them (a client's `set_*` on a radio that isn't receiving) go as one message
[topic `news:<device id>`, JSON `{"events": [[kind, value, channel], ...]}`] to the clients subscribed to it, which say them to their
`on_event` listeners (`RemoteDevice` subscribes, in a thread of its own, once a listener wants a setting kind): no client asks the
server again to learn of them.

Changes to the stream (a retune, a new gain, a flush) go to both topics as *events*: FLAG_EVENT in the header and a
JSON payload `{"seq": n, "events": [[index, kind, value, channel], ...], "stamps": [[index, seconds, channel], ...],
"discard": index, "gen": g}` (events: settings that changed; stamps: how the radio's clock read), published before any
sample from after the change. `gen` numbers the device's streams. A new stream (indices from 0) begins with an event
that also has `"start": {"channels": [...], "freq": [[channel, Hz], ...], "rate": [[channel, S/s], ...]}`, published
before its first sample and sent in the reply to the `start_rx` that made it: a client then drops what it knew of the
last stream, ignores changes of an earlier `gen`, and drops blocks and notices that were still on their way. The reply to
the call that made the change carries it too (`"stream"`), so the caller has it before its next read. A client applies
each `seq` once, as a local device would, so `read(meta=True)` reports
retunes inside a block and `set_rx_freq(..., flush=True)` skips what came before. Blocks and notices are numbered
separately, each from 0.

The reply to a `call` that may have changed something (any not read only) also says how the device is now, `"now":
{"state", "freq", "rate", "rx_channels", "tx_channels"}` (`freq` and `rate`: receive channel 0's), which a client keeps.

A client may call the methods in a device's `capabilities`: `REMOTE_METHODS` here, the driver's stage gain setters, the
methods its settings name, and the ones its class lists in `Device.REMOTE_METHODS`. `LOCAL_METHODS` are the rest of
`Device`'s, which a server never runs for a client. Every pysdrlib release speaks one `VERSION`, checked at `hello`.

Endpoints handed out by the server may contain `{host}`, which the client replaces with the host
it used to reach the C2 socket (so a server bound to 0.0.0.0 doesn't need to know its own address).
"""
import re
import json
import struct

import numpy as np

from .. import err
from .. import units
from ..base import convert

COMPLEX64_LE = np.dtype("<c8")

VERSION = 9   # server and client must agree (checked at `hello`)


class Op:
    """The `op` of a request"""
    # on the C2 socket
    HELLO, LIST, CAPS, CHOOSE, METRICS = "hello", "list", "caps", "choose", "metrics"   # (METRICS: on a control socket too)
    OPEN, ATTACH, CLAIM, RELEASE, PING, CLOSE = "open", "attach", "claim", "release", "ping", "close"
    TIME = "time"   # the server's `time.time()` now, for a client to find the offset of its own clock (no token needed)
    OPEN_TAP = "open_tap"   # a tap of a hosted device, hosted too (the device's controller makes it)
    # on a device's control socket
    CAPABILITIES, STATUS, CALL, SET_WIRE = "capabilities", "status", "call", "set_wire"


class Health:
    """The `health` of a hosted device's receive stream, in its status"""
    OK, STALLED, LOST, FAILING = "ok", "stalled", "lost", "failing"


# How many messages each socket queues (ZeroMQ's high-water marks), which is what bounds the latency of each end
RX_SEND_BLOCKS = 64      # blocks the server queues for each subscriber
RX_RECV_BLOCKS = 256     # ... and the client, which takes no more than these from its socket at a time
TX_SEND_BLOCKS = 4       # blocks to transmit queued by the client ...
TX_RECV_BLOCKS = 8       # ... and by the server: little, so that a full device queue holds the sender back

# version, format kind, bits, storage, flags (FLAG_*), channel, seq, timestamp (server time.time()), nsamples, index
# (stream index of the first sample; NO_INDEX on the TX stream, which needs none)
HEADER = struct.Struct("<6BQdIQ")
NO_INDEX = (1 << 64) - 1
KINDS = ("int", "uint", "float")
FLAG_PACKED = 1
FLAG_BIG_ENDIAN = 2
FLAG_SHM = 4
FLAG_EVENT = 8
SHM_PREFIX = b"shm:"
NEWS_PREFIX = b"news:"      # + device id: what a control set while no stream carries it says (see `news`)
PROFILE_PREFIX = b"wire:"   # + format name + ":" + device id: a device's blocks in a format of the subscriber's choosing

def profile_topic(device_id: str, name: str) -> bytes:
    """The topic of a device's blocks in wire format `name` (a `WIRE_FORMATS` name), for a client that receives in its own
    format rather than the device's (`RemoteDevice.set_rx_wire`). No topic of a device's is a prefix of another's"""
    return PROFILE_PREFIX + name.encode() + b":" + device_id.encode()

def profile_of(topic: bytes, device_id: str):
    """The wire format name of a profile topic of `device_id` (None: it isn't one, or names no format)"""
    end = b":" + device_id.encode()
    if not (topic.startswith(PROFILE_PREFIX) and topic.endswith(end)):
        return None
    name = topic[len(PROFILE_PREFIX):-len(end)].decode("ascii", "replace")
    return name if name in WIRE_FORMATS else None

# Names accepted wherever a wire format is chosen: `convert.sample_format`'s, and "ci12"/"ci12p" (12-bit I and Q in 16-bit
# words, or packed in 3 bytes). "native" is resolved per device (see `resolve_wire`).
WIRE_FORMATS = {
    "cf32": convert.FLOAT32,
    "ci16": convert.INT16,
    "ci12": convert.INT12,
    "ci12p": convert.INT12_PACKED,
    "ci8": convert.INT8,
    "cu8": convert.UINT8,
}

# Largest block published, in samples (1 MiB of complex64). Bigger reads are split.
MAX_BLOCK_SAMPLES = 131072

# The `Device` methods a client may call on a hosted device (a viewer: those `is_readonly`). A server adds the driver's own
# (see the module docs). Every public method of `Device` is here or in `LOCAL_METHODS`
REMOTE_METHODS = frozenset("""
    is_rx_antenna_auto is_tx_antenna_auto initialize start_rx stop_rx start_tx stop_tx get_tx_stats tx_pipeline get_caps get_rx_context
    set_rx_sample_rate set_tx_sample_rate get_rx_sample_rate get_tx_sample_rate
    get_controls_revision set_rx_freq tune_rx set_tx_freq get_rx_freq get_tx_freq get_rx_inverted set_rx_offset get_rx_offset get_rx_offset_range set_rx_lo_offset get_rx_lo_offset set_rx_digital_gain get_rx_digital_gain
    add_rx_notch remove_rx_notch get_rx_notches
    set_freq_correction get_freq_correction get_freq_correction_accuracy set_level_calibration get_level_calibration
    set_rx_gain set_tx_gain get_rx_gain get_tx_gain set_rx_gain_db set_tx_gain_db get_rx_gain_db get_tx_gain_db
    get_rx_gains_db get_tx_gains_db rx_gain_stages tx_gain_stages split_rx_gain_db split_tx_gain_db find_gain
    rx_gain_modes tx_gain_modes set_rx_gain_mode set_tx_gain_mode get_rx_gain_mode get_tx_gain_mode
    set_rx_bandwidth set_tx_bandwidth get_rx_bandwidth get_tx_bandwidth
    rx_antennas tx_antennas rx_antenna_info tx_antenna_info set_rx_antenna set_tx_antenna get_rx_antenna get_tx_antenna
    clock_sources set_clock_source get_clock_source set_bias_t settings set_setting get_setting
    get_chains get_ports get_rx_ports get_tx_ports get_rx_order
    sensors get_time now set_time get_rx_freq_range get_tx_freq_range measure_tx_rx_latency measure_tx_start_latency measure_rx_start_latency set_start_latency get_start_latency calibrate_tx set_tx_quality get_tx_quality status
""".split())

# Never run for a client: lifecycle is C2's job, samples are streamed, `find` looks at the server's machine and network,
# `sweep` is a generator (run client side), and what is between the radio and the air is the operator's (its frontends file)
LOCAL_METHODS = frozenset("""
    find open close track_due track_gain can abilities sample_time describe_rx_antennas describe_status stimulate set_rx_channels rate_warning set_rx_gain_headroom get_rx_gain_headroom start_rx_at start_tx_at write_burst put_on_gain host_clock_starts get_samples read read_into read_available wait_available stream flush write sweep
    on_event off_event set_description set_station disable_tx set_level_table set_gain_table get_gain_table get_rx_gain_error_db get_rx_gain_actual_db set_chains set_rx_chain set_tx_chain set_ports set_rx_order stream_start take_stream_changes set_rx_overload_level take_rx_overload open_rx_tap
""".split())

# Errors are re-raised on the client as the same type if it is one of these: pysdrlib's own, and some builtins
_ERRORS = {
    cls.__name__: cls for cls in (
        *(v for v in vars(err).values() if isinstance(v, type) and issubclass(v, err.Error)),
        ValueError, TypeError, KeyError, AttributeError, NotImplementedError, RuntimeError, TimeoutError,
    )
}
# What an error carries besides its message that code relies on (`err.NoDevice.reason`, `err.Dropped.lost`)
_ERROR_ATTRS = ("reason", "lost", "at", "now")

def openable(reply: dict) -> list:
    """The types a `hello` or `list` reply offers as a choice (`Server.openable`); an older server: all its types"""
    return reply["openable"] if "openable" in reply else reply.get("types") or []

def free_units(reply: dict) -> list:
    """The radios a `list` reply says are attached and not open on the server (it hosts none of them)"""
    return [a for a in reply.get("available", []) if not a.get("hosted")]

def mismatch(version, package, peer_version, peer_package, peer):
    """Why this side (protocol `version`, pysdrlib `package`) and `peer` ("server" or "client", running protocol
    `peer_version` and pysdrlib `peer_package`) can't talk, naming the one to update; None when they can"""
    if peer_version == version:
        return None
    me = "client" if peer == "server" else "server"
    older = peer if peer_version is None or (isinstance(peer_version, int) and peer_version < version) else me
    return (f"the {peer} runs pysdrlib {peer_package or '(an older version)'} (protocol {peer_version}) and the {me} "
            f"pysdrlib {package} (protocol {version}): update the {older} (pip install -U pysdrlib)")

def default_program() -> str:
    """The name a client reports when its caller gave none: the script or command that is running, with its subcommand
    where it is a command (`rpps rx ...`, `python -m rpps rx ...`: "rpps rx"; `scan.py ...`: "scan"; a shell with no
    script: "python")"""
    import os
    import re
    import sys
    argv = sys.argv or [""]
    first = argv[0] or ""
    name = os.path.splitext(os.path.basename(first))[0]
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    if name in ("", "-c", "-m", "-"):
        return getattr(spec, "name", None) or "python"
    command = not first.endswith(".py")   # (a console script; a script file's arguments are its own)
    if name == "__main__":   # python -m package
        name = getattr(spec, "name", "").removesuffix(".__main__") or os.path.basename(os.path.dirname(first)) or "python"
        command = True
    sub = argv[1] if command and len(argv) > 1 else ""
    return f"{name} {sub}" if re.fullmatch(r"[a-z][a-z0-9_-]*", sub) else name


def peer_of(frame):
    """Where a request came from: the client's IP address, or "pid N" on a local socket (None: not known). `frame` is a
    received message part, read with `recv_multipart(copy=False)`"""
    try:
        peer = frame.get("Peer-Address") or None
    except Exception:
        return None
    local = re.fullmatch(r"localhost:\d+:\d+:(\d+)", peer or "")   # a local (ipc) socket gives uid, gid and pid
    return f"pid {local.group(1)}" if local else peer


def describe_client(program, peer, default="a client") -> str:
    """A client for a log line: its program and where it is, as far as either is known"""
    if program and peer:
        return f"{program} at {peer}"
    return program or (f"{default} at {peer}" if peer else default)


CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_ESCAPES = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")   # the same, but for newlines and tabs

def clean(value, limit=80) -> str:
    """`value` as one line of printable text, for a log or a listing: another machine's text may not forge a line, or send
    the terminal of whoever reads it an escape sequence"""
    return " ".join(CONTROL.sub(" ", str(value)).split())[:limit]

def printable(obj):
    """A decoded reply with the control characters (but newlines and tabs) gone from its text: what a server says is
    printed by whoever asks it"""
    if isinstance(obj, str):
        return _ESCAPES.sub("", obj)
    if isinstance(obj, dict):
        return {printable(k): printable(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [printable(v) for v in obj]
    return obj

def jsonable(obj):
    """json.dumps default: numpy scalars/arrays, a few containers, and objects with a `json()`"""
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, (set, frozenset, tuple)):
        return list(obj)
    if callable(getattr(obj, "json", None)):   # RxContext, caps.Chain...: their own plain form
        return obj.json()
    raise TypeError(f"{type(obj).__name__} is not JSON serializable")

def pack(msg: dict) -> bytes:
    """JSON-encode a request or reply message"""
    return json.dumps(msg, default=jsonable, separators=(",", ":")).encode()

def _decoded(obj):
    """A `units.dB` sent as `{"__dB__": value}`"""
    if len(obj) == 1 and "__dB__" in obj:
        return units.dB(obj["__dB__"])
    return obj

def unpack(data: bytes) -> dict:
    """Decode a message. Raises `err.ProtocolError` if it isn't a JSON object"""
    try:
        msg = json.loads(data, object_hook=_decoded)
    except ValueError as e:
        raise err.ProtocolError(f"invalid message: {e}") from None
    if not isinstance(msg, dict):
        raise err.ProtocolError("message must be an object")
    return msg

def ok(req_id, result=None, stream=None, now=None) -> bytes:
    """A success reply to request `req_id`. stream: the `change` the request made to the receive stream, if any (the
    caller applies it before its next read, rather than wait for it on the stream). now: how the device is after it (see
    the module docs)"""
    msg = {"id": req_id, "ok": True, "result": result}
    if stream is not None:
        msg["stream"] = stream
    if now is not None:
        msg["now"] = now
    return pack(msg)

def fail(req_id, exc: BaseException) -> bytes:
    """An error reply to request `req_id`; the client re-raises it as the same pysdrlib error type"""
    error = {"type": type(exc).__name__, "msg": str(exc)}
    for name in _ERROR_ATTRS:
        value = getattr(exc, name, None)
        if isinstance(value, (str, int, float)):
            error[name] = value
    try:
        return pack({"id": req_id, "ok": False, "error": error})
    except (TypeError, ValueError, RecursionError):   # a request id that cannot be sent back
        return pack({"id": None, "ok": False, "error": error})

def raise_error(error: dict):
    """Raise the exception described by a reply's `error`"""
    cls = _ERRORS.get(error.get("type"), err.RemoteError)
    msg = error.get("msg", "")
    if cls is err.RemoteError and error.get("type"):
        msg = f"{error['type']}: {msg}"
    exc = cls(msg)
    for name in _ERROR_ATTRS:
        if error.get(name) is not None:
            setattr(exc, name, error[name])
    raise exc

def wire_format(name: str) -> convert.SampleFormat:
    """Name -> SampleFormat, e.g. "ci8"."""
    try:
        return WIRE_FORMATS[name]
    except KeyError:
        raise ValueError(f"unknown wire format {name!r} (have: native, {', '.join(WIRE_FORMATS)})") from None

def wire_name(fmt: convert.SampleFormat) -> str:
    """SampleFormat -> its wire name, or its description if it has none"""
    for name, known in WIRE_FORMATS.items():
        if known == fmt:
            return name
    return str(fmt)

def resolve_wire(name: str, device) -> convert.SampleFormat:
    """The format to publish `device`'s samples in: "native" is its own SAMPLE_FORMAT (complex64 if it has none)"""
    if name == "native":
        return device.SAMPLE_FORMAT or convert.FLOAT32
    return wire_format(name)

def pack_block(seq: int, timestamp: float, samples: np.ndarray, fmt: convert.SampleFormat = convert.FLOAT32, channel=0,
               index=None):
    """complex64 samples -> (header bytes, payload buffer) in wire format `fmt`"""
    if fmt == convert.FLOAT32:
        payload = np.ascontiguousarray(samples, dtype=COMPLEX64_LE)    # no copy for the usual complex64
    else:
        payload = fmt.from_complex64(samples)
    flags = (FLAG_PACKED if fmt.packed else 0) | (FLAG_BIG_ENDIAN if fmt.byteorder == ">" else 0)
    return HEADER.pack(VERSION, KINDS.index(fmt.kind), fmt.bits, fmt.storage, flags, int(channel), seq, timestamp,
                       len(samples), NO_INDEX if index is None else int(index)), payload

def pack_notice(seq: int, timestamp: float, channel: int, index: int, count: int, name: str):
    """-> (header bytes, payload bytes): a block of `count` samples from stream index `index` is in the shared-memory
    segment `name` (see the module docs)"""
    return HEADER.pack(VERSION, KINDS.index("float"), 32, 32, FLAG_SHM, int(channel), seq, timestamp, count, index), name.encode()

def unpack_notice(header: bytes, payload):
    """-> (seq, timestamp, channel, index, count, segment name) of a notice; `err.ProtocolError` if it isn't one"""
    if len(header) != HEADER.size:
        raise err.ProtocolError("bad notice header")
    version, _, _, _, flags, channel, seq, timestamp, count, index = HEADER.unpack(header)
    if version != VERSION or not flags & FLAG_SHM:
        raise err.ProtocolError("not a shared-memory notice")
    return seq, timestamp, channel, index, count, bytes(payload).decode()

def change(seq: int, events, discard: int, gen: int, start=None, stamps=(), settle=None, overload=None, ref_locked=None) -> dict:
    """A change to the receive stream (see the module docs): `events` are (index, kind, value, channel) as `Device`
    records them, `stamps` are (index, seconds, channel) readings of the radio's clock, `discard` the stream index before which samples are settling or flushed, `seq` numbers the changes of
    a device (a client applies each once: it may get one both in a reply and on the stream). gen: the number of the stream
    it changes; start: how that stream starts, in the first change of one (see the module docs). settle: how many samples
    after a change may still be settling, as the server counts them; overload: {channel: [over, total]}, the converter's
    samples at full scale counted so far where a DDC took them ({}: none counted); ref_locked: whether the radio's reference
    clock is locked, when it has changed (and at a stream's start), as the server last looked"""
    out = {"seq": int(seq), "events": [list(e) for e in events], "stamps": [list(s) for s in stamps],
           "discard": int(discard), "gen": int(gen)}
    if start is not None:
        out["start"] = start
    if settle is not None:
        out["settle"] = int(settle)
    if overload is not None:
        out["overload"] = {str(ch): [int(over), int(total)] for ch, (over, total) in overload.items()}
    if ref_locked is not None:
        out["ref_locked"] = bool(ref_locked)
    return out

def pack_event(timestamp: float, change: dict):
    """-> (header bytes, payload bytes): a `change` on the RX stream. Sent on both topics, ahead of any sample published
    after it"""
    return HEADER.pack(VERSION, KINDS.index("float"), 32, 32, FLAG_EVENT, 0, change["seq"], timestamp, 0,
                       change["discard"]), pack(change)

def is_event(header: bytes) -> bool:
    """Whether a message on the RX stream is an event (`pack_event`) rather than samples or a notice"""
    return len(header) == HEADER.size and bool(header[4] & FLAG_EVENT)

def news(events) -> bytes:
    """The payload of a message on the news topic (`NEWS_PREFIX` + the device id): controls set where no receive stream
    carries them, `[[kind, value, channel], ...]`, as `Device.on_event` told the server's listeners. The client says them to its own"""
    return pack({"events": [list(e) for e in events]})

def unpack_news(payload) -> list:
    """The `(kind, value, channel)` of each event of a news message"""
    return [(str(k), v, int(ch)) for k, v, ch in unpack(bytes(payload)).get("events", ())]

def unpack_event(payload) -> dict:
    """The `change` an event message carries"""
    return unpack(bytes(payload))

_FORMATS = {}   # (kind, bits, storage, flags) of a block header -> its SampleFormat (a stream's blocks share one)

def unpack_raw(header: bytes, payload):
    """-> (seq, timestamp, raw payload as bytes, its SampleFormat, samples, channel, index of the first sample or
    None): a block as it came, to decode later (`SampleFormat.decode_into`)"""
    if len(header) != HEADER.size:
        raise err.ProtocolError("bad block header")
    version, kind, bits, storage, flags, channel, seq, timestamp, n, index = HEADER.unpack(header)
    if version != VERSION:
        raise err.ProtocolError(f"a block of protocol {version}; this pysdrlib speaks {VERSION}: run the same "
                                "pysdrlib version on the server and the client")
    key = (kind, bits, storage, flags & (FLAG_PACKED | FLAG_BIG_ENDIAN))
    fmt = _FORMATS.get(key)
    if fmt is None:
        if kind >= len(KINDS):
            raise err.ProtocolError(f"unsupported block (format kind {kind})")
        try:
            fmt = convert.SampleFormat(KINDS[kind], bits, storage, bool(flags & FLAG_PACKED),
                                       ">" if flags & FLAG_BIG_ENDIAN else "<")
        except ValueError as e:
            raise err.ProtocolError(f"unsupported block format: {e}") from None
        _FORMATS[key] = fmt
    raw = memoryview(payload).cast("B")
    if raw.nbytes != n * fmt.bytes_per_sample:
        raise err.ProtocolError("block length mismatch")
    return seq, timestamp, raw, fmt, n, channel, None if index == NO_INDEX else index

def unpack_block(header: bytes, payload):
    """-> (seq, timestamp, complex64 samples, channel, index of the first sample or None)"""
    seq, timestamp, raw, fmt, n, channel, index = unpack_raw(header, payload)
    samples = np.empty(n, dtype=np.complex64)
    fmt.decode_into(raw, samples)
    return seq, timestamp, samples, channel, index

# Methods that only read but aren't named get_ or split_ (some are drivers' own)
_READS = frozenset({"settings", "clock_sources", "rx_antennas", "tx_antennas", "rx_antenna_info", "tx_antenna_info",
                    "rx_gain_stages", "tx_gain_stages", "rx_gain_modes", "tx_gain_modes", "sensors"})

def is_readonly(method: str) -> bool:
    """Methods a viewer (no controller token) may call"""
    return method.startswith(("get_", "split_")) or method in _READS
