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
             {"id": int, "ok": false, "error": {"type": str, "msg": str, "reason"?: str}}   (reason: err.NoDevice's)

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

Changes to the stream (a retune, a new gain, a flush) go to both topics as *events*: FLAG_EVENT in the header and a
JSON payload `{"seq": n, "events": [[index, kind, value, channel], ...], "discard": index, "gen": g}`, published before any
sample from after the change. `gen` numbers the device's streams. A new stream (indices from 0) begins with an event
that also has `"start": {"channels": [...], "freq": [[channel, Hz], ...], "rate": [[channel, S/s], ...]}`, published
before its first sample and sent in the reply to the `start_rx` that made it: a client then drops what it knew of the
last stream, ignores changes of an earlier `gen`, and drops blocks and notices that were still on their way. `gen` and
`start` are additions to protocol 4: a 0.5.2 client ignores them, and from a 0.5.2 server, which sends neither, a
client tells a new stream by its indices going back. A `call` of `start_rx` says `"keeps_stream": true` if the client
keeps what it has received when the device is receiving already; for one that doesn't (0.5.2), the server then moves
the stream to new rings. The reply to the call that made the change carries it too (`"stream"`), so the caller
has it before its next read. A client applies each `seq` once, as a local device would, so `read(meta=True)` reports
retunes inside a block and `set_rx_freq(..., flush=True)` skips what came before. Blocks and notices are numbered
separately, each from 0.

Endpoints handed out by the server may contain `{host}`, which the client replaces with the host
it used to reach the C2 socket (so a server bound to 0.0.0.0 doesn't need to know its own address).
"""
import json
import struct

import numpy as np

from .. import err
from .. import units
from ..base import convert

COMPLEX64_LE = np.dtype("<c8")

VERSION = 5   # 5: status says "freq" and "rate" (were "cf" and "Fs"); gains in dB cross as units.dB; "open" says whether it added the device. 4: stream events (FLAG_EVENT, "stream" in replies). Server and client must agree (checked at `hello`)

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

# Names accepted wherever a wire format is chosen. "native" is resolved per device (see `resolve_wire`).
WIRE_FORMATS = {
    "complex64": convert.FLOAT32,
    "float32": convert.FLOAT32,
    "int8": convert.INT8,
    "uint8": convert.UINT8,
    "int12": convert.INT12,
    "int12p": convert.INT12_PACKED,
    "int16": convert.INT16,
}

# Largest block published, in samples (1 MiB of complex64). Bigger reads are split.
MAX_BLOCK_SAMPLES = 131072

# Device methods that are never callable remotely: lifecycle is C2's job and samples are streamed.
BLOCKED_METHODS = frozenset({"open", "close", "get_samples", "read", "read_into", "read_available", "wait_available", "stream", "flush", "write",
                             "set_chains", "set_rx_chain", "set_tx_chain", "set_ports", "set_rx_order",    # (the server's frontends file)
                             "find", "sweep", "pump"})   # (find looks at the server's machine and network, sweep is a generator run client side, pump is a simulator's test hook that holds the device)

# Errors are re-raised on the client as the same type if it is one of these
_ERRORS = {
    cls.__name__: cls for cls in (
        err.InvalidValue, err.NoDevice, err.NotOpen, err.RemoteError, err.NotController, err.Busy, err.ProtocolError,
        err.NotSupported, err.NotStreaming, err.Timeout, err.StreamStalled, err.Dropped,
        ValueError, TypeError, KeyError, AttributeError, NotImplementedError, RuntimeError, TimeoutError,
    )
}

def mismatch(version, package, peer_version, peer_package, peer):
    """Why this side (protocol `version`, pysdrlib `package`) and `peer` ("server" or "client", running protocol
    `peer_version` and pysdrlib `peer_package`) can't talk, naming the one to update; None when they can"""
    if peer_version == version:
        return None
    me = "client" if peer == "server" else "server"
    older = peer if peer_version is None or (isinstance(peer_version, int) and peer_version < version) else me
    return (f"the {peer} runs pysdrlib {peer_package or '(an older version)'} (protocol {peer_version}) and the {me} "
            f"pysdrlib {package} (protocol {version}): update the {older} (pip install -U pysdrlib)")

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

def ok(req_id, result=None, stream=None) -> bytes:
    """A success reply to request `req_id`. stream: the `change` the request made to the receive stream, if any (the
    caller applies it before its next read, rather than wait for it on the stream)"""
    msg = {"id": req_id, "ok": True, "result": result}
    if stream is not None:
        msg["stream"] = stream
    return pack(msg)

def fail(req_id, exc: BaseException) -> bytes:
    """An error reply to request `req_id`; the client re-raises it as the same pysdrlib error type"""
    error = {"type": type(exc).__name__, "msg": str(exc)}
    if getattr(exc, "reason", None) is not None:   # err.NoDevice's
        error["reason"] = exc.reason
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
    if error.get("reason") is not None:
        exc.reason = error["reason"]
    raise exc

def wire_format(name: str) -> convert.SampleFormat:
    """Name -> SampleFormat, e.g. "int8"."""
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

def change(seq: int, events, discard: int, gen=None, start=None) -> dict:
    """A change to the receive stream (see the module docs): `events` are (index, kind, value, channel) as `Device`
    records them, `discard` the stream index before which samples are settling or flushed, `seq` numbers the changes of
    a device (a client applies each once: it may get one both in a reply and on the stream). gen: the number of the stream
    it changes; start: how that stream starts, in the first change of one (see the module docs)"""
    out = {"seq": int(seq), "events": [list(e) for e in events], "discard": int(discard)}
    if gen is not None:
        out["gen"] = int(gen)
    if start is not None:
        out["start"] = start
    return out

def pack_event(timestamp: float, change: dict):
    """-> (header bytes, payload bytes): a `change` on the RX stream. Sent on both topics, ahead of any sample published
    after it"""
    return HEADER.pack(VERSION, KINDS.index("float"), 32, 32, FLAG_EVENT, 0, change["seq"], timestamp, 0,
                       change["discard"]), pack(change)

def is_event(header: bytes) -> bool:
    """Whether a message on the RX stream is an event (`pack_event`) rather than samples or a notice"""
    return len(header) == HEADER.size and bool(header[4] & FLAG_EVENT)

def unpack_event(payload) -> dict:
    """The `change` an event message carries"""
    return unpack(bytes(payload))

def unpack_block(header: bytes, payload):
    """-> (seq, timestamp, complex64 samples, channel, index of the first sample or None)"""
    if len(header) != HEADER.size:
        raise err.ProtocolError("bad block header")
    version, kind, bits, storage, flags, channel, seq, timestamp, n, index = HEADER.unpack(header)
    if version != VERSION:
        raise err.ProtocolError(f"a block of protocol {version}; this pysdrlib speaks {VERSION}: run the same "
                                "pysdrlib version on the server and the client")
    if kind >= len(KINDS):
        raise err.ProtocolError(f"unsupported block (format kind {kind})")
    try:
        fmt = convert.SampleFormat(KINDS[kind], bits, storage, bool(flags & FLAG_PACKED),
                                   ">" if flags & FLAG_BIG_ENDIAN else "<")
    except ValueError as e:
        raise err.ProtocolError(f"unsupported block format: {e}") from None
    if memoryview(payload).nbytes != n * fmt.bytes_per_sample:
        raise err.ProtocolError("block length mismatch")
    if fmt == convert.FLOAT32:
        samples = np.frombuffer(payload, dtype=COMPLEX64_LE).astype(np.complex64, copy=False)
    else:
        samples = fmt.to_complex64(payload)
    return seq, timestamp, samples, channel, None if index == NO_INDEX else index

def is_readonly(method: str) -> bool:
    """Methods a viewer (no controller token) may call"""
    return method.startswith(("get_", "split_"))
