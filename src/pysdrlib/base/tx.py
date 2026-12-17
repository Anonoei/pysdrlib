"""The transmit side of a `Device` (`TxState`): which stream a `write` belongs to, what each channel's queue has taken
past the others, and the loop that queues a block without ever hanging"""
import time

import numpy as np

from .. import err
from . import settings


class TxState:
    def __init__(self):
        self._epoch = 0     # counts transmit streams started and stopped: a `write` ends with the one it began in
        self._ahead = {}    # slot -> samples queued past what `write` has returned (its channels took unevenly)

    def restart(self):
        """A transmit stream starts or ends: a `write` under way ends, and nothing is owed to the next"""
        self._epoch += 1
        self._ahead = {}

    def write(self, x, slots, timeout, *, put, check, transmitting, gone, stall, rate, name, held=None):
        """The loop of `Device.write`: queue row k of `x` on slot `slots[k]`, in short waits, until all of it is queued
        on every slot, the time is up or the stream ends. Returns how many samples are queued on all of them. What some
        took beyond that is kept, and the next write doesn't send it to them again, so they stay aligned.
        put: (samples, timeout, slot=) -> how many were queued; check: raises if transmitting failed; transmitting: ()
        -> whether still; gone: called with an err.StreamStalled before it is raised (it may raise something else);
        stall: seconds a queue may take nothing (None: for ever); rate: () -> the transmit rate; name: the device's; held: ()
        -> seconds the queue is held back by a timed start (None: never), which are not a stall"""
        epoch = self._epoch

        def ended():   # stopped or closed under us (by another thread)
            return epoch != self._epoch or not transmitting()

        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        tick = settings.device.READ_SLICE
        ahead = self._ahead
        n, done = x.shape[1], 0
        step = n if len(slots) == 1 else settings.tx.CHUNK
        moved = time.monotonic()   # when a queue last took something
        while done < n and not ended():
            want = reach = min(step, n - done)
            took, began = 0, time.monotonic()
            try:
                # the channel furthest behind first: the others are offered no more than it has then
                for k, slot in sorted(enumerate(slots), key=lambda ks: ahead.get(ks[1], 0)):
                    have = ahead.get(slot, 0)
                    if have < reach:
                        wait = tick if deadline is None else max(0.0, min(tick, deadline - time.monotonic()))
                        got = put(np.ascontiguousarray(x[k, done + have:done + reach]), wait, slot=slot)
                        have = ahead[slot] = have + got
                        took += got
                    reach = min(reach, have)
                if not ended():
                    check()
            except err.StreamStalled as exc:
                if ended():
                    break
                gone(exc)
                raise
            except Exception:
                if ended():
                    break
                raise
            for slot in slots:
                ahead[slot] = ahead.get(slot, 0) - reach
            done += reach
            now = time.monotonic()
            if took or reach:
                moved = now
            if deadline is not None and now >= deadline and reach < want:   # timed out
                break
            if held is not None and (hold := held()):
                moved = max(moved, now + hold)   # (the wait for a stall begins when the queue is let go)
            if not (took or reach) and not ended():
                if stall is not None and now - moved > stall:
                    # (a queue taking whole blocks is quiet for as long as one takes to send)
                    speed = rate()
                    if now - moved > stall + (min(want, settings.tx.BLOCK) / speed if speed else 0.0):
                        exc = err.StreamStalled(f"{name} stopped transmitting: its queue took nothing for "
                                                f"{now - moved:.1f}s. Call stop_tx() and start_tx() to restart it")
                        gone(exc)
                        raise exc
                if now - began < 0.001:
                    time.sleep(0.001)   # (a queue that refuses at once)
        return done
