"""How a `RemoteDevice` holds the samples that reach it: blocks off the socket (`SocketReceiver`), or the server's
shared-memory rings (`RingReceiver`). The device owns the SUB socket and the receive lock: every method here is called
with that held. Channels are the device's channel numbers.
"""
import collections
import time

import numpy as np

from .. import shm
from . import protocol
from . import settings


def _nothing():
    return np.empty(0, dtype=np.complex64)


class Arrival:
    """What has come from the server, however samples arrive (it outlasts a change of receiver)"""
    def __init__(self):
        self.lost = {}              # channel -> samples lost between the server and here since start_rx
        self.time = None            # time.monotonic() of the last block or notice
        self.dropped_blocks = 0     # RX blocks lost between server and here (detected by sequence number)
        self.reconnected()

    def reconnected(self):
        self.heard = False          # a block or notice has arrived on this connection
        self.stale = None           # blocks dropped so far while those of the last stream may still arrive (None: none may)

    def expect_stale(self):
        """A reply said a new stream has started: what is on its way from the last one is to be dropped"""
        if self.heard:
            self.stale = 0

    def is_stale(self, index):
        """Whether a block (or notice) from sample `index` is one of the last stream's, still on its way when a reply said
        a new one had started. The new one's first change comes ahead of its samples (should the socket have dropped that,
        its sample 0, or too many blocks without either, ends the wait)"""
        if self.stale is None:
            return False
        if index and self.stale < settings.receive.STALE_LIMIT:
            self.stale += 1
            return True
        self.stale = None
        return False


class Receiver:
    """The interface of the two ways of receiving. restarted(): called when a message shows the stream started again,
    before what it carries is kept"""
    kind = None             # "zmq" or "shm"

    def __init__(self, arrival: Arrival, restarted):
        self.arrival = arrival
        self.restarted = restarted
        self.from_start = False   # a stream next heard of is one this client saw (or made) start: take it from its first sample

    def topic(self, device_id: str, wire=None) -> bytes:
        """What to subscribe to. wire: the format to receive blocks in (a `protocol.WIRE_FORMATS` name; None: the
        device's)"""
        raise NotImplementedError

    def take(self, header, payload):
        """A message that is not a stream change. -> why this way of receiving can't go on, or None"""
        raise NotImplementedError

    def queued(self, channel) -> int:
        """Samples ready to read"""
        raise NotImplementedError

    def read_into(self, out, channel, timeout, pull, check, wait):
        """Up to len(out) samples into `out`, waiting up to `timeout` seconds: (how many, index of the first).
        pull(seconds): take in messages; check(): raise if the device is closing; wait(): wait until len(out) are queued
        (or `timeout`)"""
        raise NotImplementedError

    def read(self, count, channel, read_into):
        """(up to `count` samples that have arrived, index of the first). read_into(out): the device's own, not waiting"""
        raise NotImplementedError

    def take_all(self, channel):
        """(every sample not yet read, the index after the last of them)"""
        raise NotImplementedError

    def position(self, channel) -> int:
        """The index the next sample to arrive gets"""
        raise NotImplementedError

    def seen(self, channel) -> int:
        """The index up to which this client has received"""
        raise NotImplementedError

    def flush(self, channel) -> int:
        """Discard what is queued; returns how many"""
        raise NotImplementedError

    def restart(self):
        """The stream started again: positions in the last one are void"""

    def drop(self):
        """Throw away the last stream's samples"""

    def close(self):
        """Let go of what is mapped"""


class SocketReceiver(Receiver):
    """Blocks off the socket, queued per channel as they came (raw), and decoded straight into what reads them"""
    kind = "zmq"

    def __init__(self, arrival, restarted):
        super().__init__(arrival, restarted)
        self._last_seq = None
        self._bufs = {}             # channel -> deque of [index of first sample, raw bytes, SampleFormat, samples] not yet read
        self._queued = {}           # channel -> samples in its deque
        self._ends = {}             # channel -> index after the last sample received

    def topic(self, device_id, wire=None):
        return device_id.encode() if wire is None else protocol.profile_topic(device_id, wire)

    def take(self, header, payload):
        arrival = self.arrival
        seq, _, raw, fmt, n, channel, index = protocol.unpack_raw(header, payload)
        if self._last_seq is not None and seq > self._last_seq + 1:
            arrival.dropped_blocks += seq - self._last_seq - 1
        self._last_seq = seq
        if arrival.is_stale(index):
            return None
        arrival.heard = True
        if index < self._ends.get(channel, 0):   # the indices went back: someone restarted the stream
            self.restarted()
        if index > self._ends.get(channel, index):   # blocks the socket dropped on the way
            arrival.lost[channel] = arrival.lost.get(channel, 0) + index - self._ends[channel]
        if n:
            self._bufs.setdefault(channel, collections.deque()).append([index, raw, fmt, n])
            self._queued[channel] = self._queued.get(channel, 0) + n
        self._ends[channel] = index + n
        arrival.time = time.monotonic()
        return None

    def queued(self, channel):
        return self._queued.get(channel, 0)

    def read_into(self, out, channel, timeout, pull, check, wait):
        wait()
        return self._fill(out, channel)

    def _fill(self, out, channel):
        """Decode queued blocks into `out` while they follow on from each other (a gap between two shows as the next
        read's index): (how many, index of the first)"""
        blocks = self._bufs.get(channel)
        if not blocks:
            return 0, self._ends.get(channel, 0)
        first = blocks[0][0]
        got, want = 0, len(out)
        while blocks and got < want and blocks[0][0] == first + got:
            block = blocks[0]
            index, raw, fmt, n = block
            k = fmt.decode_into(raw, out[got:])
            got += k
            if k < n:   # (the rest stays queued)
                block[0], block[1], block[3] = index + k, raw[k * fmt.bytes_per_sample:], n - k
            else:
                blocks.popleft()
        self._queued[channel] -= got
        return got, first

    def read(self, count, channel, read_into):
        out = np.empty(min(count, self.queued(channel)), dtype=np.complex64)
        n, index = self._fill(out, channel)
        return out[:n], index

    def take_all(self, channel):
        blocks = self._bufs.pop(channel, ())
        count = self._queued.pop(channel, 0)
        if not blocks:
            return _nothing(), None
        out, at = np.empty(count, dtype=np.complex64), 0
        for _, raw, fmt, n in blocks:
            at += fmt.decode_into(raw, out[at:at + n])
        return out, blocks[-1][0] + blocks[-1][3]

    def position(self, channel):
        return self._ends.get(channel, 0)

    def seen(self, channel):
        return self._ends.get(channel, 0)

    def flush(self, channel):
        self._bufs.pop(channel, None)
        return self._queued.pop(channel, 0)

    def restart(self):
        self._ends.clear()

    def drop(self):
        self._bufs.clear()
        self._queued.clear()


class RingReceiver(Receiver):
    """The server's shared-memory ring of each channel; the socket only says when it has written"""
    kind = "shm"

    def __init__(self, arrival, restarted):
        super().__init__(arrival, restarted)
        self.rings = {}             # channel -> shm.ShmReader of the stream's ring
        self._retired = collections.deque(maxlen=32)   # names of the rings closed (an old stream's)
        self._pos = {}              # channel -> stream index of the next sample to read from its ring

    def topic(self, device_id, wire=None):
        return protocol.SHM_PREFIX + device_id.encode()   # (complex64 in the ring: no format to choose)

    def take(self, header, payload):
        """A block was written to a ring: attach to the ring if it is a new one, and note when it arrived"""
        arrival = self.arrival
        _, _, channel, index, count, name = protocol.unpack_notice(header, payload)
        if arrival.is_stale(index):
            return None
        arrival.heard = True
        arrival.time = time.monotonic()
        reader = self.rings.get(channel)
        if reader is not None and reader.name == name:
            return None
        if not name:
            return "the server could not make a shared-memory segment"
        if not shm.SEGMENT_NAME.fullmatch(name):   # a server names its own segments: no other name is one to map
            return f"{name!r} is not the name of a segment of a server's"
        if name in self._retired:   # sent before the stream it belongs to was stopped
            return None
        try:
            new = shm.ShmReader(name)
        except (FileNotFoundError, ValueError, OSError) as exc:
            return f"{name} can't be attached: {exc}"
        # A new stream is read from its first sample; one already running, from this block on
        restarted = reader is not None and reader.stream_id != new.stream_id
        fresh = self.from_start or restarted
        if restarted:
            self.restarted()
        if reader is not None:
            if not restarted:   # the same stream on a new ring: read on from where we were
                fresh, index = False, self._pos[channel]
            reader.close()
        self.rings[channel], self._pos[channel] = new, 0 if fresh else index
        return None

    def queued(self, channel):
        reader = self.rings.get(channel)
        return 0 if reader is None else max(0, min(reader.head - self._pos[channel], reader.ring.capacity))

    def read_into(self, out, channel, timeout, pull, check, wait):
        """Straight from the ring into `out`, returning as soon as there is anything"""
        deadline = time.monotonic() + timeout
        pull(0)   # changes (events) already sent apply to what is read now
        while True:
            check()
            reader = self.rings.get(channel)
            if reader is not None:
                pos = self._pos[channel]
                n, first = reader.read(out, pos)
                if n or first > pos:   # data, or the reader was lapped or in a gap: go on from there
                    self.arrival.lost[channel] = self.arrival.lost.get(channel, 0) + first - pos
                    self._pos[channel] = first + n
                    if n:
                        return n, first
                    continue
            left = deadline - time.monotonic()
            if left <= 0:
                return 0, self._pos.get(channel, 0)
            pull(min(left, 0.1))   # until the server writes again

    def read(self, count, channel, read_into):
        out = np.empty(count, dtype=np.complex64)
        n, first = read_into(out)
        return out[:n], first

    def take_all(self, channel):
        """Everything in a channel's ring since this client last read it (gaps skipped)"""
        reader = self.rings.get(channel)
        parts = []
        while reader is not None:
            pos = self._pos[channel]
            out = np.empty(min(max(reader.head - pos, 1), 1 << 22), dtype=np.complex64)
            n, first = reader.read(out, pos)
            self._pos[channel] = first + n
            if n:
                parts.append(out[:n])
            elif first == pos:
                break
        x = np.concatenate(parts) if len(parts) > 1 else (parts[0] if parts else _nothing())
        return x, self._pos.get(channel)

    def position(self, channel):
        reader = self.rings.get(channel)
        return 0 if reader is None else reader.head

    def seen(self, channel):
        return self._pos.get(channel, 0)

    def flush(self, channel):
        reader = self.rings.get(channel)
        if reader is None:
            return 0
        skipped, self._pos[channel] = self.queued(channel), reader.head
        return skipped

    def drop(self):
        for reader in self.rings.values():
            self._retired.append(reader.name)   # a notice of it still on its way must not bring it back
            reader.close()
        self.rings.clear()
        self._pos.clear()

    def close(self):
        self.drop()
