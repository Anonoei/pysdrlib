"""For a child process that a test sends a signal to"""
import signal
import sys


def deliverable():
    """`preexec_fn` of a child that a signal is sent to: SIGINT is handled as usual, and none of the signals is blocked. A
    shell that started the tests in the background leaves SIGINT ignored, and a worker that blocks signals on its thread
    leaves them blocked: the child inherits both, and never sees the signal"""
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})


def popen_options():
    """`subprocess.Popen` keywords for such a child (none on Windows, which has no such inheritance)"""
    return {} if sys.platform == "win32" else {"preexec_fn": deliverable}
