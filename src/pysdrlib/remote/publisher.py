"""What a hosted device receives, published: the pump thread that reads it, the stream's changes, who is subscribed,
and the shared-memory rings. See `protocol` for what goes over the RX socket.

`lock` is the device's: reads and the changes that go with them are taken inside it, publishing happens outside it. Only
the pump thread sends on the RX socket.
"""
import collections
import time

import zmq

from .. import err
from .. import shm
from ..base.stream import SETTING_KINDS
from . import protocol
from . import settings


class Publisher:
    """The receive side of one hosted device (`worker.DeviceWorker` owns the device and starts the `run` thread)"""

    def __init__(self, sock, dev_id, device, lock, streaming, stop, rate, log, wire, shm_enabled=True, shm_samples=None):
        """sock: an XPUB socket, not yet bound. streaming, stop: the worker's events: whether there is anything to
        read, and to end. rate(): the receive sample rate, for sizing blocks. wire: format blocks are published in"""
        self.id = dev_id
        self.device = device
        self.lock = lock
        self.streaming = streaming
        self.wire = wire
        self.log = log
        self.health = protocol.Health.OK        # of the receive stream (`protocol.Health`, in `list`)
        self.shm_enabled = bool(shm_enabled)    # offer clients on this machine the samples in shared memory
        self._stop = stop
        self._rate = rate
        self._seq = 0                           # numbers the blocks sent (a client sees a gap as blocks lost) ...
        self._notice_seq = 0                    # ... and, apart, the shared-memory notices
        self._sent_discard = 0                  # the device's flush point last sent to clients (see `take_changes`)
        self._sent_settle = None                # ... and its settling
        self._sent_overload, self._overload_at = {}, 0.0   # ... and its converter's full-scale counts, and when
        self._sent_lock, self._lock_at = None, 0.0   # the reference lock last sent, and when it was last looked at
        self._overloading = False               # (the last sent had new ones: one more says that they stopped)
        self._change_seq = 0                    # numbers the stream changes
        self._changes = []                      # ... taken from the device, not yet published (guarded by `lock`)
        self._starting = None                   # how a new stream starts, until a change has said so (see `new_stream`)
        self._device_streams = device.stream_number   # streams a relay's upstream has seen start
        self._shm_samples = shm_samples         # ring capacity in samples (default: settings.publisher.SHM_SECONDS at the device's top rate)
        self._rings = {}                        # channel -> shm.ShmWriter of the current stream
        self._stream_gen = 0                    # numbers the streams (see `new_stream`): a new one gets new rings
        self._ring_gen = -1
        self._ring_failed = False
        self._ends = {}                         # channel -> index after the last sample read of this stream
        self._subs = {}                         # topic -> subscribers, from the RX socket's subscription messages
        self._topic = dev_id.encode()
        self._shm_topic = protocol.SHM_PREFIX + self._topic
        self._news_topic = protocol.NEWS_PREFIX + self._topic
        self._news = collections.deque()        # controls set where no stream carried them, until published (see `_publish_news`)
        self._dev_id = dev_id
        self._profiles = {}                     # topic -> SampleFormat: the formats clients asked for (set_rx_wire)
        self._counters = dict.fromkeys(("rx_samples", "rx_blocks", "rx_bytes", "shm_notices"), 0)
        self.sock = sock                        # a PUB that also says who subscribed to what
        # VERBOSE, not VERBOSER: the socket then reports every subscribe, and an unsubscribe only when the last subscriber of
        # a topic goes. (VERBOSER reports them all, so anyone could cut off a real subscriber with a forged unsubscribe.)
        sock.setsockopt(zmq.XPUB_VERBOSE, 1)
        sock.setsockopt(zmq.SNDHWM, protocol.RX_SEND_BLOCKS)
        sock.setsockopt(zmq.MAXMSGSIZE, settings.publisher.MAX_SUBSCRIPTION_BYTES)   # all it is sent are subscriptions

    def hear_controls(self):
        """Say to the news topic the controls set while no stream carries them (the device's `on_event`: it says a control set
        with nothing receiving at once, and in the stream's events while one is)"""
        self.device.on_event(lambda e: self._news.append((e.kind, e.value, e.channel)), kinds=SETTING_KINDS)

    def _publish_news(self):
        """The controls set since the last time, to whoever subscribed to the news (pump thread only)"""
        if not self._news:
            return
        events = []
        while self._news:
            events.append(self._news.popleft())
        if self._subs.get(self._news_topic):
            self.sock.send_multipart([self._news_topic, protocol.news(events)])

    # --- who listens --- #
    def subscribers(self, topic: bytes) -> int:
        """Subscribers to a topic of this device (its id, or that with `protocol.SHM_PREFIX`)"""
        return self._subs.get(topic, 0)

    def listened(self) -> bool:
        """Whether anyone is subscribed"""
        return any(list(self._subs.values()))

    def metrics(self) -> dict:
        """What was published since the device was hosted, and to how many subscribers"""
        c = dict(self._counters)
        return {"samples": c["rx_samples"], "blocks": c["rx_blocks"], "bytes": c["rx_bytes"],
                "shm_notices": c["shm_notices"], "wire": protocol.wire_name(self.wire),
                "socket_subscribers": self.subscribers(self._topic) + sum(self.subscribers(t) for t in self._profiles),
                "shm_subscribers": self.subscribers(self._shm_topic),
                "profiles": {protocol.wire_name(f): self.subscribers(t) for t, f in self._profiles.items() if self.subscribers(t)}}

    # --- the pump thread --- #
    def run(self):
        """The pump thread's body (`_pump`): it ends quietly when the ZeroMQ context is torn down under it, as a server does when it
        gives up on a radio that won't answer"""
        try:
            self._pump()
        except zmq.ContextTerminated:
            return
        except zmq.ZMQError:
            if not self._stop.is_set():
                raise

    def _pump(self):
        """Publish every channel the device streams, each block tagged with its channel and the index of its first
        sample, so clients keep the channels apart and aligned and see where samples were lost"""
        stalled = False   # log a stall once, not on every poll
        broken = False    # likewise a failing device (e.g. unplugged while streaming)
        while not self._stop.is_set():
            if not self.streaming.wait(settings.server.POLL_MS / 1000):
                self._poll_subscriptions()
                self._publish_news()
                continue
            failed = True
            try:
                self._poll_subscriptions()
                self._publish_news()
                channels = tuple(self.device.rx_channels)
                # Until a block's worth has arrived (the GIL is free meanwhile): publishing each USB packet as it comes
                # costs several times the CPU of publishing a couple of milliseconds at once
                batch = min(protocol.MAX_BLOCK_SAMPLES, max(settings.publisher.MIN_BATCH, int(settings.publisher.BATCH_SECONDS * self._rate())))
                self.device.wait_available(settings.publisher.MAX_WAIT, channels[0], batch)
                with self.lock:   # a change (set_rx_freq...) lands entirely before or after: its event precedes its samples
                    reads = [(ch, *self.device.read_available(ch)) for ch in channels]
                    # a stream that started again without a start_rx here: someone else restarted it (a relay's upstream
                    # says so), or the device did by itself (its indices went back)
                    if (self.device.stream_number != self._device_streams
                            or any(len(x) and index < self._ends.get(ch, 0) for ch, x, index in reads)):
                        self.new_stream()
                    for ch, x, index in reads:
                        if len(x):
                            self._ends[ch] = index + len(x)
                    self.take_changes()   # after reading: a change the device made itself, inside what was read, too
                    changes, self._changes = self._changes, []
                    gen = self._stream_gen   # the stream what was just read belongs to
                self._publish_changes(changes)
                for ch, samples, index in reads:
                    if len(samples):
                        self._publish(ch, samples, index, gen)
                if broken:
                    self.log.info("%s: reading the device works again", self.id)
                stalled = False
                broken = False
                failed = False
                if any(len(x) for _, x, _ in reads):
                    self.health = protocol.Health.OK
            except err.StreamStalled as exc:
                self.health = protocol.Health.LOST if isinstance(exc, err.Lost) else protocol.Health.STALLED
                if not stalled:
                    self.log.warning("%s", exc)
                    stalled = True
            except Exception:
                if not self._stop.is_set() and self.streaming.is_set() and self.device.state.get("rx") and not broken:
                    broken = True
                    self.health = protocol.Health.FAILING
                    self.log.exception("%s: reading the device failed (disconnected? retrying)", self.id)
            if failed:
                time.sleep(settings.server.IDLE_SLEEP)

    def _poll_subscriptions(self):
        """Count who subscribes to what (the RX socket reports every subscribe and unsubscribe). A bounded number at a
        time: someone subscribing without end must not keep the pump from the samples"""
        for _ in range(settings.publisher.SUBSCRIPTIONS_PER_POLL):
            if not self.sock.poll(0):
                return
            msg = self.sock.recv()
            # Only a subscribe (1) or unsubscribe (0) to one of this device's own two topics means anything: the rest is
            # whatever a stranger sent. An unsubscribe comes only when the last subscriber of a topic has gone.
            if len(msg) < 2 or msg[0] not in (0, 1):
                continue
            topic = bytes(msg[1:])
            if topic not in (self._topic, self._shm_topic, self._news_topic):   # a profile (a client's own format), or nothing of ours
                name = protocol.profile_of(topic, self._dev_id)
                if name is None:
                    continue
                self._profiles.setdefault(topic, protocol.wire_format(name))
            self._subs[topic] = self._subs.get(topic, 0) + 1 if msg[0] == 1 else 0

    # --- the stream and its changes (call with `lock` held) --- #
    def new_stream(self):
        """A new receive stream: indices from 0 again, new rings, and what was queued about the last one is void. The next
        change says how it starts. Call with `lock` held"""
        self._stream_gen += 1
        self._ends = {}
        self._changes = []
        self._sent_discard = 0   # the device's flush point
        self._sent_settle, self._sent_overload, self._overload_at, self._overloading = None, {}, 0.0, False
        self._sent_lock, self._lock_at = None, 0.0   # (a new stream says it again)
        self._device_streams = self.device.stream_number
        self._starting = self.device.stream_start()

    def take_changes(self):
        """The stream changes the device recorded since the last look (retunes, gains, flushes, clock stamps), as a
        `protocol.change` queued for the pump to publish (None: none). Taken from the device, since the server reads it
        with `read_available`, which never reports them. Call with `lock` held"""
        start = self._starting
        # (a device that isn't receiving has no stream to change: `find_gain` leaves its flush point behind)
        if start is None and not self.device.state.get("rx"):
            return None
        taken = self.device.take_stream_changes()
        events, stamps, discard = taken.events, taken.stamps, taken.discard
        for _, kind, value, channel in events:   # (the controls set while a stream runs, for a client that doesn't read it)
            if kind in SETTING_KINDS or kind.startswith("set:"):
                self._news.append((kind, value, channel))
        settle, overload = taken.settle, self._overload_news(taken.overload)
        lock = self._lock_news(start is not None or bool(events))
        if (start is None and not events and not stamps and discard == self._sent_discard and overload is None
                and settle == self._sent_settle and lock is None):
            return None
        self._starting = None
        self._sent_discard, self._sent_settle = discard, settle
        self._change_seq += 1
        change = protocol.change(self._change_seq, events, discard, self._stream_gen, start, stamps, settle, overload, lock)
        self._changes.append(change)
        return change

    def _lock_news(self, why):
        """Whether the radio's reference is locked, when it is new to the clients. The hardware says nothing of its own, so it is
        looked at when something may have changed it (`why`: a stream starting, a setting changed), at most every
        `settings.publisher.LOCK_MIN` seconds, never on a timer. None: nothing to say (or the radio doesn't say)"""
        now = time.monotonic()
        if not why or now - self._lock_at < settings.publisher.LOCK_MIN:
            return None
        self._lock_at = now
        try:
            locked = self.device.sensors().get("ref_locked") if self.device.caps.sensors else None
        except Exception:
            return None
        if locked is None or locked == self._sent_lock:
            return None
        self._sent_lock = locked
        return locked

    def _overload_news(self, counts):
        """The converter's full-scale counts, when clients should have them again: some arrived (or have just stopped),
        or counting began or ended. At most every `settings.publisher.OVERLOAD_EVERY` seconds. None: nothing to say"""
        now = time.monotonic()
        if now - self._overload_at < settings.publisher.OVERLOAD_EVERY:
            return None
        self._overload_at = now
        before = self._sent_overload
        more = any(over != before.get(ch, (0, 0))[0] for ch, (over, _) in counts.items())
        if counts.keys() == before.keys() and not more and not self._overloading:
            return None
        self._sent_overload, self._overloading = counts, more
        return counts

    # --- publishing (pump thread) --- #
    def _publish_changes(self, changes):
        """Changes to every topic subscribed: they precede the samples in each (pump thread only: it alone sends on the RX socket)"""
        for change in changes:
            header, payload = protocol.pack_event(time.time(), change)
            for topic in (self._topic, self._shm_topic, *self._profiles):
                if self._subs.get(topic):
                    self.sock.send_multipart([topic, header, payload])

    def _publish(self, ch, samples, index, gen):
        """One read of a channel of stream `gen`, to whoever wants it: into shared memory (and a notice, for clients on this
        machine), as blocks over the socket (for the rest)"""
        now = time.time()
        self._counters["rx_samples"] += len(samples)
        if self._subs.get(self._shm_topic):
            ring = self._ring(ch, gen) if self.shm_enabled else None
            if ring is not None:
                ring.publish(samples, index)
            header, payload = protocol.pack_notice(self._notice_seq, now, ch, index, len(samples), ring.name if ring else "")
            self._notice_seq += 1
            self._counters["shm_notices"] += 1
            self.sock.send_multipart([self._shm_topic, header, payload])
        # Blocks over the socket: in the device's wire format, and in each format a client asked for (each encoded once,
        # a topic for each). A block has one sequence number in all of them
        topics = [(t, self.wire) for t in (self._topic,) if self._subs.get(t)]
        topics += [(t, f) for t, f in self._profiles.items() if self._subs.get(t)]
        if not topics:
            return
        for i in range(0, len(samples), protocol.MAX_BLOCK_SAMPLES):
            block, packed = samples[i:i + protocol.MAX_BLOCK_SAMPLES], {}
            for topic, fmt in topics:
                if fmt not in packed:
                    packed[fmt] = protocol.pack_block(self._seq, now, block, fmt, channel=ch, index=index + i)
                header, payload = packed[fmt]
                self._counters["rx_blocks"] += 1
                self._counters["rx_bytes"] += len(header) + payload.nbytes
                self.sock.send_multipart([topic, header, payload], copy=False)
            self._seq += 1

    def _ring(self, ch, gen):
        """The shared-memory ring of a channel of stream `gen`, made when first needed (None: it can't be made)"""
        if self._ring_gen != gen:   # a new stream: its own rings
            self._destroy_rings()
            self._ring_gen, self._ring_failed = gen, False
        ring = self._rings.get(ch)
        if ring is None and not self._ring_failed:
            top = max((r.hi for r in self.device.caps.rates), default=20e6)
            wanted = self._shm_samples or int(settings.publisher.SHM_SECONDS * top)
            capacity = shm.fit_capacity(wanted, floor=1 if self._shm_samples else None)
            try:
                if not capacity:
                    raise OSError("no room in /dev/shm")
                ring = self._rings[ch] = shm.ShmWriter(capacity, gen)
            except (OSError, ValueError) as exc:
                self.log.warning("no shared memory for %s (%s): clients on this machine use the socket", self.id, exc)
                self._ring_failed = True
        return ring

    def _destroy_rings(self):
        for ring in self._rings.values():
            ring.destroy()
        self._rings.clear()

    # --- from other threads --- #
    def end_streams(self):
        """Mark the current stream's rings ended (a relay, when the far device stops)"""
        for ring in list(self._rings.values()):
            ring.close_stream()

    def close(self):
        """Remove the rings and close the socket (call once the pump thread has ended)"""
        self._destroy_rings()
        self.sock.close(0)
