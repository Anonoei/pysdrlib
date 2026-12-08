"""Samples from a server: what a client receives over the socket and over shared memory, from a simulated radio served
in this process

    python tools/bench_remote.py                    # max: as fast as it goes; 20M: paced at 20 MS/s, what arrives
    python tools/bench_remote.py --seconds 3 --check

`max` runs the radio unpaced (realtime=False): the server publishes and the client reads as fast as each can, so the
rate is the pipeline's limit. `20M` paces it at 20 MS/s (a HackRF's most): all of it should arrive.
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bench  # noqa: E402

from pysdrlib.remote import RemoteDevice, Server  # noqa: E402

BLOCK = 65536


def receive(server, transport, realtime, rate, seconds):
    """(MS/s received, the fraction of what the radio produced that arrived)"""
    d = RemoteDevice(server.endpoint, "sim", transport=transport, init_kwargs={"realtime": realtime}, program="bench")
    d.open()
    try:
        d.initialize(freq=100e6, rate=rate)
        d.start_rx()
        d.read(BLOCK, timeout=5)   # (started: the stream is flowing)
        got = lost = 0
        start = time.perf_counter()
        while time.perf_counter() - start < seconds:
            _, meta = d.read(BLOCK, timeout=5, meta=True)
            got += BLOCK
            lost += meta.dropped
        elapsed = time.perf_counter() - start
        d.stop_rx()
    finally:
        d.close()
    return got / elapsed / 1e6, got / (got + lost) if got + lost else 0.0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seconds", type=float, default=2.0)
    _bench.add_args(ap)
    args = ap.parse_args(argv)
    rec = _bench.Record("remote")
    with Server("tcp://127.0.0.1:0", devices=["sim"], lease=0) as server:
        for transport in ("zmq", "shm"):
            rate, _ = receive(server, transport, False, 60e6, args.seconds)
            rec.add(f"{transport}.max", rate, "MS/s", "higher")
            paced, fraction = receive(server, transport, True, 20e6, args.seconds)
            rec.add(f"{transport}.20M.delivered", fraction, "of produced", "higher", tol=0.001)
            print(f"  {transport:<4} max {rate:7.1f} MS/s   at 20 MS/s: {paced:5.1f} MS/s, {fraction:.4%} delivered")
    return _bench.finish(args, rec)


if __name__ == "__main__":
    sys.exit(main())
