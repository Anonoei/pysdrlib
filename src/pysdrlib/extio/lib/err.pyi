"""Errors of the compiled extension, made when it is imported (see hardware_pybind.hpp)"""
from pysdrlib import err

class ExtIOError(err.Error):
    ...

class INVALID_PARAM(ExtIOError):
    ...

class NOT_FOUND(ExtIOError):
    ...

class NOT_OPEN(ExtIOError, err.NotOpen):
    ...
