"""What `server.py` and the halves of `Server` share"""
from . import protocol

# Drivers that open no radio but reach elsewhere (they bind and connect sockets on the server's machine, or hand over what
# other programs of its user publish): a client gets them only if the operator names them
OPERATOR_ONLY = ("tcpiq", "udpiq", "shm")

_clean = protocol.clean

def _program(name):
    """The program name a client gave, tidied for logs and `list` (None if it gave none)"""
    if name is None:
        return None
    return _clean(name) or None
