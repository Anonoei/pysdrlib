"""Errors of the compiled extension, made when it is imported (see hardware_pybind.hpp)"""
from pysdrlib import err

class RTLSDRError(err.Error):
    ...

class BUSY(RTLSDRError):
    ...

class INVALID_PARAM(RTLSDRError):
    ...

class NOT_FOUND(RTLSDRError):
    ...

class NOT_OPEN(RTLSDRError, err.NotOpen):
    ...

class OPEN_FAILED(RTLSDRError):
    """The dongle is there but could not be opened: no permission, or something else has it"""
