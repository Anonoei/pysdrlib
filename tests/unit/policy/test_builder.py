"""tools/builder.py is one file shared by pysdrlib, RPPS and pyspecan, as is this test. To change it: change it in one,
copy both files to the other two. What one project needs alone goes in its tools/builder_local.py"""
import hashlib
from pathlib import Path

SHA256 = "75d06b687da04fab2d51682e6e6b00013bb2c2bff6f371a220bff255bad89473"


def test_builder_is_the_shared_file():
    root = next(p for p in Path(__file__).resolve().parents if (p / "pyproject.toml").is_file())
    text = (root / "tools" / "builder.py").read_bytes().replace(b"\r\n", b"\n")   # (a Windows checkout)
    assert hashlib.sha256(text).hexdigest() == SHA256, "tools/builder.py is shared: see this file's docstring"
