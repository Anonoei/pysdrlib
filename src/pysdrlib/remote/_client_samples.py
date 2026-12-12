"""`RemoteDevice`'s samples: what arrives from the server, and what `write` sends it"""
import functools
import time
import numpy as np
import zmq
from .. import err
from ..base.device import Device
from ._client_calls import _Restarted
from ..base.stream import StreamChanges
from ..base.watchdog import StreamStats
from . import protocol
from . import settings
from .control import Channel


def _rx_synced(method):
    """Run a method that touches the receive state with its lock held: a program can read on one thread while another calls
    the device (start_rx, flush), and a server relaying a remote device does exactly that"""
    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with self._rx_lock:
            return method(self, *args, **kwargs)
    return locked


class _Samples:
    # --- samples --- #
    # The server publishes every channel it streams in blocks tagged with the channel and the index of their first
    # sample. They are kept per channel here; Device.read (and read(channel=(0, 1)), stream(), gaps...) reads them
    # through the receive hooks below, as it reads a local device's queues.
    def _check_closing(self):
        if self._closing or self._sub is None:
            raise err.NotOpen(f"{self.id} was closed")

    @_rx_synced
    def _pull(self, timeout):
        """Take the blocks that have arrived, waiting up to `timeout` seconds for the first. At most as many as the
        socket queues (RCVHWM): a server producing faster than they can be decoded must not keep this from returning"""
        self._check_closing()
        wait = max(0, int(timeout * 1000))
        for _ in range(protocol.RX_RECV_BLOCKS):
            if not self._sub.poll(wait):
                break
            wait = 0
            _, header, payload = self._sub.recv_multipart(copy=False)
            if protocol.is_event(header.bytes):
                self._apply_change(protocol.unpack_event(payload.buffer), streamed=True)
                continue
            why = self._receiver.take(header.bytes, payload.buffer)
            if why:   # (the receiver can't go on)
                self._use_sockets(why)

    def _apply_change(self, change, streamed=False):
        """A change to the stream on the server (retunes, gains, a flush; see `protocol.change`): recorded as
        `Device._note` records a local device's, so `read` reports it in RxMeta and skips what a flush discarded. Each
        once: the caller gets its own both in the reply and on the stream (`streamed`). A change of a new stream resets
        what was known of the last one; one of an earlier stream is ignored"""
        gen, start = change["gen"], change.get("start")
        if self._gen is not None and gen < self._gen:
            return
        if gen != self._gen and (start is not None or self._gen is not None):
            self._new_stream(start)
            if not streamed and start:
                self._arrival.expect_stale()
        self._gen = gen
        if streamed:
            self._arrival.stale = None
        seq = change["seq"]
        if seq in self._changes_seen:
            return
        if len(self._changes_seen) > 4096:
            self._changes_seen.clear()
        self._changes_seen.add(seq)
        for index, kind, value, ch in change.get("events", ()):
            self._seed_now(kind, ch)
            self._rxstate.record(int(index), kind, value, ch)
        for index, seconds, ch in change.get("stamps", ()):
            self._rxstate.stamp(int(index), seconds, ch)
        discard = int(change.get("discard", 0))
        if discard > self._rxstate.discard:   # (the same one again says nothing about the changes since)
            self._rxstate.discard_before(discard)
            self._overload_stale = set(self._overload_counts)
        if "settle" in change:
            self._server_settle = int(change["settle"])
        if "ref_locked" in change:
            self._set_ref_lock(bool(change["ref_locked"]))
        if "overload" in change:
            counts = {int(ch): tuple(now) for ch, now in change["overload"].items()}
            self._overload_live = {ch for ch, (over, _) in counts.items()
                                   if over != self._overload_counts.get(ch, (0, 0))[0]}
            self._overload_counts = counts
            if not self._overload_counts:
                self._overload_seen.clear()

    def _settle_samples(self):
        # (the server's: it knows what its DDC and its hardware have in transit)
        return super()._settle_samples() if self._server_settle is None else self._server_settle

    def _rx_overload_counts(self):   # (a relay's, for its own clients)
        return dict(self._overload_counts)

    def take_rx_overload(self, channels, who="find_gain"):
        """As the radio's (`Device.take_rx_overload`), from the counts the server sends with the stream: a few times a
        second, so a read between two of them gets the last figure again (0 once the server says it stopped: it sends
        no more after that)"""
        if any(ch not in self._overload_counts for ch in channels):
            return None
        shares = []
        for ch in channels:
            now = self._overload_counts[ch]
            before, share = self._overload_seen.get((who, ch), ((0, 0), 0.0))
            over, total = now[0] - before[0], now[1] - before[1]
            if total > 0:
                share = over / total
            elif total < 0:   # (counted from zero again: a new stream)
                share = now[0] / now[1] if now[1] else 0.0
            elif ch not in self._overload_live:
                share = 0.0
            self._overload_seen[(who, ch)] = (now, share)
            shares.append(share)
        return shares

    def _seed_now(self, kind, channel):
        """Before a change of `kind` is recorded: what was in effect until then (the blocks before it are labelled
        with that, not with the new value)"""
        before = {"freq": self._rx_freq, "rate": self._rx_rate}.get(kind)
        if before is not None:
            self._rxstate.seed(kind, channel, before)

    @property
    def stream_number(self):
        """Counts the streams seen to start (a relay's server follows it)"""
        return self._streams

    @_rx_synced
    def take_stream_changes(self) -> StreamChanges:
        return super().take_stream_changes()   # (not while a read on another thread is adding them)
    take_stream_changes.__doc__ = Device.take_stream_changes.__doc__

    def _stream_restarted(self):
        """A new stream (indices from 0 again): the last one's positions, flush point and changes are void"""
        self._streams += 1
        self._rxstate.reset()
        self._receiver.restart()
        self._arrival.lost.clear()

    def _new_stream(self, start):
        """The server's stream started again: forget the last one, and take how this one starts (`start`, see `protocol`;
        None if that message was missed)"""
        self._stream_restarted()
        self._receiver.drop()
        self._receiver.from_start = True
        if not start:
            return
        self._state["rx"] = True
        self._rx_channels = tuple(start["channels"])
        for kind in ("freq", "rate"):
            values = {ch: value for ch, value in start[kind] if value is not None}
            for ch, value in values.items():
                self._rxstate.starts_at(kind, ch, value)
            if values:
                self._assume(**{kind: values.get(0, next(iter(values.values())))})

    def _queued(self, channel):
        return self._receiver.queued(channel)

    @_rx_synced
    def _drop_received(self):
        if self._sub is not None:
            self._pull(0)
        self._arrival.time = self._idle_since = None
        self._stream_restarted()
        self._receiver.drop()   # the old stream's; the new one has rings of its own
        self._receiver.from_start = self.is_controller

    def _rx_idle(self):
        """Nothing has arrived for `stall_timeout` seconds: ask the server (at most once per `stall_timeout`) whether
        it is there and how its device is. err.Lost when it doesn't answer, no longer hosts the device or the device
        is gone or failing (with `reconnect`: reconnects, and the read goes on); err.StreamStalled when the device
        stopped delivering"""
        try:
            self._probe_idle()
        except err.Lost as e:
            if not self.reconnect or self._closing:
                raise
            self._reconnect(str(e))

    def _probe_idle(self):
        if self.stall_timeout is None:
            return
        now = time.monotonic()
        last = self._arrival.time if self._arrival.time is not None else self._idle_since
        if last is None:
            self._idle_since = now
            return
        if now - last < self.stall_timeout or now - self._probed < self.stall_timeout:
            return
        self._probed = now
        try:
            ch = Channel(self.address, min(self.timeout, settings.client.PROBE_TIMEOUT))
            try:
                hosted = {d["id"]: d for d in ch.request(protocol.Op.LIST)["devices"]}
            finally:
                ch.close()
        except (TimeoutError, zmq.ZMQError) as e:
            raise err.Lost(f"{self.id}: no samples for {now - last:.1f}s, and the server at {self.address} doesn't "
                           f"answer ({e})") from None
        status = hosted.get(self.id)
        if status is None:
            raise err.Lost(f"{self.id}: the server at {self.address} no longer hosts it")
        health = status["health"]
        if health in (protocol.Health.LOST, protocol.Health.FAILING):
            raise err.Lost(f"{self.id}: the server's device is {'gone' if health == protocol.Health.LOST else 'failing'}")
        if health == protocol.Health.STALLED:
            raise err.StreamStalled(f"{self.id}: the server's device stopped delivering samples")
        if not status["state"]["rx"]:
            raise err.NotStreaming(f"{self.id} isn't receiving on the server (its controller stopped it)")

    @_rx_synced
    def _rx_wait(self, count, timeout, slot=0):
        channel = self._rx_channels[slot]
        deadline = time.monotonic() + timeout
        # What has arrived is queued here: `read(latest=True)` looks for the newest of it. Not once this much waits: for
        # a reader slower than the radio the rest stays with the socket, which bounds it
        if self._queued(channel) < settings.client.QUEUE_SECONDS * (self._rx_rate or 0):
            self._pull(0)
        while self._queued(channel) < count:
            self._check_closing()
            left = deadline - time.monotonic()
            if left <= 0:
                break
            self._pull(min(left, 0.1))
        return self._queued(channel)

    @_rx_synced
    def _rx_read_into(self, out, timeout, slot=0):
        n, first = self._receiver.read_into(out, self._rx_channels[slot], timeout, self._pull, self._check_closing,
                                            lambda: self._rx_wait(len(out), timeout, slot=slot))
        reading = self._aligning
        if n and getattr(reading, "streams", None) is not None:
            if not reading.got:   # a stream that started before this read had any samples is the one it reads
                reading.streams, reading.got = self._streams, True
        return n, first

    @_rx_synced
    def _rx_read(self, count, slot=0):
        return self._receiver.read(count, self._rx_channels[slot], lambda out: self._rx_read_into(out, 0.0, slot))

    @_rx_synced
    def _rx_position(self, slot=0):
        age = None if self._arrival.time is None else time.monotonic() - self._arrival.time
        return self._receiver.position(self._rx_channels[slot]), age

    @_rx_synced
    def _rx_flush(self, slot=0):
        self._pull(0)
        return self._receiver.flush(self._rx_channels[slot])

    @property
    def stats(self) -> StreamStats:
        """What this client has received of the first channel since `start_rx`: `samples`, `dropped` (lost between the
        server and here: blocks the socket dropped, or samples a slow reader was lapped for in shared memory) and `age` (since
        the server last wrote). `missing` and `stalls` are counted by the server's own device, not here"""
        channel = self._rx_channels[0]
        age = None if self._arrival.time is None else time.monotonic() - self._arrival.time
        seen = self._receiver.seen(channel)
        lost = self._arrival.lost.get(channel, 0)
        return StreamStats(max(0, seen - lost), lost, 0, 0, age)

    # A new stream's indices start again: once a read of several channels has samples of one stream, reading on into the
    # next would skip it up to where the first had got. Such a read starts over, on the new stream
    def _read_aligned(self, count, timeout, meta, channels, until=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                self._aligning.streams, self._aligning.got = self._streams, False
                left = None if deadline is None else max(0.0, deadline - time.monotonic())
                try:
                    return super()._read_aligned(count, left, meta, channels, until)
                except _Restarted:
                    continue
        finally:
            self._aligning.streams = None

    def _read_into(self, out, timeout, channel, skip_to=0, until=None):
        self._check_aligning()
        m = super()._read_into(out, timeout, channel, skip_to, until)
        self._check_aligning()
        return m

    def _check_aligning(self):
        reading = self._aligning
        if getattr(reading, "streams", None) is not None and reading.got and reading.streams != self._streams:
            raise _Restarted

    @_rx_synced
    def _refresh_locks(self, trigger=False):
        # (the server says what moved its reference lock, with the stream: `_set_ref_lock`, so no message for a trigger)
        if not trigger:
            super()._refresh_locks(False)

    def _meta(self, first, count, channel, gaps, discarded):
        return super()._meta(first, count, channel, gaps, discarded)   # (not while another thread starts a new stream)

    @_rx_synced
    def get_samples(self, timeout=0.0) -> np.ndarray:
        """All samples of the first streaming channel received since the last call. Waits up to `timeout` seconds
        for the first block. See `read` for exact counts, several channels and stream metadata"""
        self._ensure_open("get_samples")
        channel = self._rx_channels[0]
        self._rx_wait(1, timeout)   # (not one `_pull`: a message with no samples, a retune's, would end the wait)
        self._pull(0)
        x, end = self._receiver.take_all(channel)
        if len(x):   # handed out: the next `read` follows on, rather than reporting them lost
            self._rxstate.handed_out(channel, end)
        return x

    # --- transmitting: Device.write sends the blocks to the server, which writes them to the device --- #
    def _tx_write(self, samples, timeout, slot=0):
        if self._tx is None:
            if not self.token:
                raise err.NotController("only the controller can transmit")
            raise err.NotOpen(f"{self.id} was closed")
        if not self.token:   # lost since the stream was started: the server would drop the blocks
            raise err.NotController(f"no longer the controller of {self.id}: claim() it again to transmit")
        channel = self._tx_channels[slot]
        fmt = self._tx_format()
        done = 0
        for i in range(0, len(samples), protocol.MAX_BLOCK_SAMPLES):
            part = samples[i:i + protocol.MAX_BLOCK_SAMPLES]
            header, payload = protocol.pack_block(self._tx_seq, time.time(), part, fmt, channel=channel)
            token = self.token
            if not token:
                raise err.NotController(f"no longer the controller of {self.id}: claim() it again to transmit")
            try:
                with self._tx_lock:
                    if self._tx is None:
                        raise err.NotOpen(f"{self.id} was closed")
                    self._tx.setsockopt(zmq.SNDTIMEO, -1 if timeout is None or timeout < 0 else int(timeout * 1000))
                    self._tx.send_multipart([token.encode(), header, payload], copy=False)
            except zmq.Again:   # the server (the device's queue) is full: timed out
                break
            self._tx_seq += 1
            done += len(part)
        return done

    def _tx_stats(self, slot=0):
        stats = self._call("get_tx_stats", self._tx_channels[slot])
        stats.pop("block", None)   # (`_tx_flush`'s)
        return stats

    def stop_tx(self, drain=False):
        self._ensure_open("stop_tx")
        self._txstate.restart()   # first: a `write` another thread is in sends no more
        drained = False
        try:
            if drain:
                self._tx_flush()
                drained = True
        finally:
            self._call("stop_tx", **({"drain": True} if drained else {}))
    stop_tx.__doc__ = Device.stop_tx.__doc__

    def _tx_flush(self):
        """Wait until the server has given its radio every block written, those still on their way (more than a second
        of them at 1 MS/s) included. Its `stop_tx(drain=True)` then waits for the radio to send them"""
        sent = self._tx_seq
        if not (self.token and self.state["tx"] and sent > self._tx_from):
            return
        taken, since = -1, time.monotonic()
        while True:
            now = self._call("get_tx_stats", self._tx_channels[0]).get("block")
            if now is None or now >= sent - 1:
                return
            if now != taken:
                taken, since = now, time.monotonic()
            elif time.monotonic() - since > settings.client.TX_FLUSH_STALL:
                self.log.warning("%s: the server stopped taking samples with some still on their way: they aren't sent", self.id)
                return
            time.sleep(0.01)
