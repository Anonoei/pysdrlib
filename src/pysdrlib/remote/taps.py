"""A tap of a hosted device, hosted too: `Server.open_tap`. Another channel from the same radio, with its own centre and
rate (`NativeDevice.open_rx_tap`), reached like any hosted device: its own sockets and shared-memory rings, so any number of
clients read it (the client that opened it controls it: its `set_rx_offset` moves it). It goes when its client does, or
the radio it taps does.
"""
from .. import err
from ..base.tap import TapDevice
from . import settings
from .worker import DeviceWorker, Sockets


class TapWorker(DeviceWorker):
    """A hosted tap. `parent` is the id of the hosted device it taps"""
    transient = True

    def __init__(self, net: Sockets, dev_id: str, parent: str, device: TapDevice, wire="native", shm=True, shm_samples=None):
        self.parent = parent
        super().__init__(net, dev_id, "tap", device, wire, shm, shm_samples)

    def serial(self):
        return None


def host(net: Sockets, dev_id: str, parent, offset, rate, channel, wire, shm, shm_samples) -> TapWorker:
    """A tap of `parent` (a `DeviceWorker`), made and hosted under `dev_id`. The radio is spoken to with its lock held;
    `err.Busy` if a call into it has the lock too long (this runs on the C2 thread, which answers everyone)"""
    if not callable(getattr(parent.device, "open_rx_tap", None)):
        raise err.NotSupported(f"{parent.id} has no software DDC to make a tap with")
    if not parent.lock.acquire(timeout=settings.server.TAP_WAIT):
        raise err.Busy(f"{parent.id} is busy with another call: try again")
    try:
        tap = parent.device.open_rx_tap(offset=0.0 if offset is None else offset, rate=rate, channel=channel or 0)
    finally:
        parent.lock.release()
    try:
        device = TapDevice(tap)
        device.open()
        return TapWorker(net, dev_id, parent.id, device, wire, shm, shm_samples)
    except BaseException:
        tap.close()
        raise
