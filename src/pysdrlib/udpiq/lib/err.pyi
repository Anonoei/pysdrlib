"""Errors of the compiled extension, made when it is imported (see hardware_pybind.hpp)"""
from pysdrlib import err

class UdpIqError(err.Error):
    ...

class BIND(UdpIqError):
    """Could not listen on the address: in use, not this machine's, or no permission"""

class BUSY(UdpIqError):
    ...

class FAILED(UdpIqError):
    ...

class NOT_OPEN(UdpIqError, err.NotOpen):
    ...
