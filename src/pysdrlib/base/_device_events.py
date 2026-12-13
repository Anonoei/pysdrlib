"""`Device`'s events: what a receive stream tells a program is wrong, to poll or be called with"""
import collections
import time

from .. import logger
from . import settings
from .stream import RxEvent, SETTING_KINDS

_log = logger.new("events")


class _Events:
    def _init_events(self):
        self.events = collections.deque(maxlen=settings.events.KEEP)   # the newest `RxEvent`s, the newest last (`on_event`)
        self._listeners = []
        self._pending = collections.deque()   # events found in another thread, announced by the next read
        self._lock_state = None     # whether everything was locked at the last ask (None: not asked yet)
        self._ref_now = None        # the reference's lock at the last ask: `RxMeta.ref_locked`
        self._tx_underruns = 0      # the underruns of the transmit stream already reported
        self._tx_asked = 0.0        # time.monotonic() the transmit counts were last read for events
        self._lock_fresh = True     # a stream just started: the next block asks about the locks
        self._lock_asked = 0.0      # time.monotonic() the locks were last asked about

    def on_event(self, callback, kinds=None):
        """Call `callback(RxEvent)` for what a receive stream reports, in the thread that read it (there is no thread of its
        own: a callback that blocks holds the next read, and one that raises is logged and skipped). Returns `callback`, so
        it also decorates. The kinds, `RxEvent.kind`:

        - "freq", "rate", "gain", "bandwidth", "antenna", "reconnect"...: a setting changed (or a remote device's link was made
          again) at stream index `index`: the same facts as `RxMeta.events`, with the setting's new value in `value`, so one
          listener hears everything about the stream
        - "loss": samples were lost (`missing` of them), one event for each gap of `RxMeta.gaps`: `index` is the first sample after
          it, `value` its offset in the block
        - "overload": a block's converter reached full scale (`value`: the share of samples there, `RxMeta.overload`, over
          `settings.events.OVERLOAD`)
        - "stall": the stream stopped delivering (`err.StreamStalled`, raised after the event; the reason is `detail`)
        - "underrun": the transmit stream sent `missing` samples of silence for want of samples written (`write` wasn't keeping
          up; `index`: the samples sent so far). Found while writing, at most every `settings.events.TX_CHECK` seconds, and
          only while someone is listening
        - "tx_stall": the transmit queue took nothing for `stall_timeout` seconds (before `err.StreamStalled` is raised from
          `write`)
        - "unlocked" / "locked": the reference clock (`ref_locked`) or the synthesizers (`lo_locked`) lost or regained lock
          (`detail` says which). The hardware gives no notice of it, so the radio is asked when something may have changed it
          (a stream starting, a setting changed, samples lost), and on a timer every `settings.events.LOCK_CHECK` seconds only
          while a listener wants these kinds (`kinds=` without them asks nothing on a timer)

        A control set while nothing is receiving is said at once, as the same kind (`SETTING_KINDS`: "gain_mode", "ppm", "lo_offset"...);
        while a stream runs it is in `RxMeta.events`, which `on_event` repeats as the stream is read. A remote device hears
        the first from the server, in a thread of its own, so its callback runs there: a program that shows controls
        rebuilds them from these, in place of asking the radio again on a timer (`get_controls_revision` says whether any changed)

        Every event is also kept in `events` (the newest 100), whether or not anyone listens.

        kinds: only these kinds (a set of names; None: all). A program that reads `RxMeta.events` already has the setting kinds
        (`pysdrlib.base.stream.SETTING_KINDS`) with its samples, and hears the rest with `kinds=` of those it lacks: the facts about a
        block are in its `RxMeta`, and `on_event` mirrors them for listeners that don't read blocks, so take each kind from
        one of the two"""
        wanted = None if kinds is None else frozenset(kinds)
        self._listeners.append((callback, wanted))
        return callback

    def off_event(self, callback):
        """Stop calling `callback` (what `on_event` took). Raises `ValueError` if it wasn't added"""
        for entry in self._listeners:
            if entry[0] == callback:
                self._listeners.remove(entry)
                return
        raise ValueError(f"{callback!r} was not added with on_event")

    def _emit(self, event):
        self.events.append(event)
        for callback, wanted in list(self._listeners):
            if wanted is not None and event.kind not in wanted:
                continue
            try:
                callback(event)
            except Exception:
                _log.exception("an on_event callback raised")

    def _set_ref_lock(self, locked):
        """The reference lock was learned from elsewhere than a query (a remote device's server says it with the stream, in
        another thread): keep it for `RxMeta.ref_locked`, and queue the event for the next read to announce"""
        before, self._ref_now = self._ref_now, locked
        if before is not None and before != locked:
            self._pending.append(RxEvent("locked" if locked else "unlocked", self._rx_channels[0], 0,
                                         detail="ref_locked", time=time.monotonic()))

    def _announce(self, metas):
        """After a read: the events its blocks' `RxMeta` and the radio's locks carry"""
        while self._pending:
            self._emit(self._pending.popleft())
        for m in metas if isinstance(metas, list) else [metas]:
            for offset, missing in m.gaps:   # each gap where it is: `index` is the first sample after it
                at = m.index_at(offset) if 0 < offset < m.count else m.index
                self._emit(RxEvent("loss", m.channel, at, missing, value=offset, hw_time=m.hw_time, time=m.time))
            for e in m.events:   # a setting that changed inside the block (`RxMeta.events`), at its sample's stream index
                at = m.index_at(e.offset) if 0 <= e.offset < m.count else m.index
                self._emit(RxEvent(e.kind, e.channel, at, value=e.value, hw_time=m.hw_time, time=m.time))
            if m.overload is not None and m.overload > settings.events.OVERLOAD:
                self._emit(RxEvent("overload", m.channel, m.index, value=m.overload, hw_time=m.hw_time, time=m.time))
        if self._listeners:
            self._refresh_locks()

    def _announce_tx(self):
        """After a write: the transmit stream's new underruns, asked at most every `settings.events.TX_CHECK` seconds"""
        now = time.monotonic()
        if not self._listeners or now - self._tx_asked < settings.events.TX_CHECK:
            return
        self._tx_asked = now
        try:
            stats = self.get_tx_stats()
        except Exception:   # (a radio with no counts)
            return
        new = int(stats.get("underruns", 0)) - self._tx_underruns
        if new > 0:
            self._tx_underruns += new
            self._emit(RxEvent("underrun", self._tx_channels[0], int(stats.get("sent", 0)), new, time=now))

    def _announce_tx_stall(self, exc):
        self._emit(RxEvent("tx_stall", self._tx_channels[0], 0, detail=str(exc), time=time.monotonic()))

    def _announce_stall(self, exc, channel=None):
        """A stream stalled: `index` is the stream's next sample, where the missing ones begin"""
        channel = self._rx_channels[0] if channel is None else channel
        self._emit(RxEvent("stall", channel, int(self._rxstate.expected(channel)), detail=str(exc), time=time.monotonic()))

    def _lock_wanted(self):
        """Whether a listener asked for lock events (all kinds, or "locked"/"unlocked"): the only thing that makes the radio
        be asked about its locks on a timer"""
        return any(wanted is None or wanted & {"locked", "unlocked"} for _, wanted in self._listeners)

    def _refresh_locks(self, trigger=False):
        """Ask the radio whether it is locked and keep the answer for `RxMeta.ref_locked`, reporting a change as an event.
        There is no notification from the hardware, so the radio is asked only when something may have changed it
        (`trigger`: a stream starting, a setting changed, samples lost: at most every `settings.events.TRIGGER_CHECK`
        seconds), and on a timer (`settings.events.LOCK_CHECK`) only while a listener wants lock events"""
        watched = self._lock_wanted()
        if not (trigger or watched):
            return
        try:
            if not self.caps.sensors:
                return
        except Exception:   # (not open enough to say)
            return
        now = time.monotonic()
        if now - self._lock_asked < (settings.events.TRIGGER_CHECK if trigger else settings.events.LOCK_CHECK):
            return
        self._lock_asked = now
        try:
            have = self.sensors()
        except Exception:
            return
        locks = {k: have.get(k) for k in ("ref_locked", "lo_locked")}
        if all(v is None for v in locks.values()):
            return
        self._ref_now = locks["ref_locked"]
        state = all(v is not False for v in locks.values())
        if self._lock_state is not None and state != self._lock_state:
            lost = [k for k, v in locks.items() if v is False]
            self._emit(RxEvent("locked" if state else "unlocked", self._rx_channels[0], 0, time=now,
                               detail=", ".join(lost) if lost else "locks regained"))
        self._lock_state = state
