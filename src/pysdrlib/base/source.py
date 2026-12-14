"""`StreamSource`: what the devices that receive a stream, not a radio, share"""
from .native import NativeDevice


class StreamSource(NativeDevice):
    """A `NativeDevice` whose samples come from a stream (a socket, a ring, a file) rather than hardware: the sender
    decides the frequency, the gain and the channels, so setting them changes nothing here (`caps` holds the values
    to what the sender says). A subclass overrides what it does use"""

    def _set_rx_freq(self, freq, channel=0):
        pass   # declared, not sent

    def _set_rx_gain(self, gain, channel=0):
        return {}   # no stages: initialize asks what was set

    def _set_rx_channels(self, channels):
        pass

    def _set_tx_channels(self, channels):
        pass
