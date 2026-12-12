"""A simulated radio's transmit queue (`Sim(tx_queue=seconds)`): what `write` takes stays here until its time at the
transmit rate comes, and only then goes out. What is still here when the stream stops never does"""
import collections
import threading
import time

import numpy as np

from . import settings


class TxQueue:
    def __init__(self, seconds, rate, send):
        """seconds: what the queue holds, of each channel. rate: (channel) -> samples a second. send: (channel,
        samples), called from the queue's thread"""
        self.seconds, self._rate, self._send = float(seconds), rate, send
        self._cond = threading.Condition()
        self._blocks = {}    # channel -> the writes waiting
        self._pending = {}   # channel -> samples in them
        self._due = {}       # channel -> when its next sample goes out
        self._closed = False
        self.error = None    # what ended the sending
        self._thread = threading.Thread(target=self._run, name="pysdrlib-sim-tx", daemon=True)
        self._thread.start()

    def put(self, channel, samples, timeout, most):
        """Queue as much of `samples` as fits (waiting up to `timeout` for any room), no more than `most` at a time.
        Returns how many"""
        capacity = max(1, min(most, int(self.seconds * self._rate(channel))))
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                room = capacity - self._pending.get(channel, 0)
                if room > 0 or self._closed:
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    return 0
                self._cond.wait(left)
            if self._closed:
                return 0
            x = np.array(samples[:room], dtype=np.complex64)   # (the caller's array is theirs again)
            if len(x):
                if not self._pending.get(channel):   # it had run dry: these go out from now
                    self._due[channel] = max(self._due.get(channel, 0.0), time.monotonic())
                self._blocks.setdefault(channel, collections.deque()).append(x)
                self._pending[channel] = self._pending.get(channel, 0) + len(x)
                self._cond.notify_all()
            return len(x)

    def pending(self, channel):
        with self._cond:
            return self._pending.get(channel, 0)

    def close(self):
        """Stop sending, at once. Returns {channel: samples never sent}"""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._thread.join()
        unsent, self._pending, self._blocks = self._pending, {}, {}
        return unsent

    def _next(self):
        """The (channel, piece) to send now, or None and how long until there is one"""
        now, wait = time.monotonic(), None
        for channel, blocks in self._blocks.items():
            if not blocks:
                continue
            ahead = self._due[channel] - now - settings.txqueue.LEAD
            if ahead > 0:
                wait = ahead if wait is None else min(wait, ahead)
                continue
            rate = self._rate(channel)
            n = max(1, int(rate * settings.txqueue.PIECE))
            x = blocks.popleft()
            if len(x) > n:
                blocks.appendleft(x[n:])
                x = x[:n]
            self._due[channel] += len(x) / rate
            return (channel, x), None
        return None, wait

    def _run(self):
        while True:
            with self._cond:
                piece, wait = self._next()
                while piece is None and not self._closed:
                    self._cond.wait(wait)
                    piece, wait = self._next()
                if self._closed:
                    return
            channel, x = piece
            try:
                self._send(channel, x)
            except Exception as exc:
                self.error = exc
                return
            with self._cond:   # (only now is it no longer pending: a drain waits for it to be out)
                self._pending[channel] -= len(x)
                self._cond.notify_all()
