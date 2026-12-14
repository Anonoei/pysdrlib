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


def take_request(sock):
    """One request off a router socket: (the sender's identity, its address as the transport gives it, the frames after
    the identity). The caller answers with `sock.send_multipart([ident, reply])`"""
    frames = sock.recv_multipart(copy=False)
    peer = protocol.peer_of(frames[-1])
    frames = [f.bytes for f in frames]
    return frames[0], peer, frames[1:]


def unpack_request(frames):
    """The message in a request's frames (what follows the identity): a request is one frame"""
    from .. import err
    if len(frames) != 1:
        raise err.ProtocolError(f"a request is one frame, not {len(frames)}")
    return protocol.unpack(frames[0])
