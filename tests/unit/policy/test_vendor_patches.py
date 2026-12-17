"""pysdrlib's patches to vendored libraries (tools/vendor/<name>/patches/*.patch) are in the snapshots and named there"""
import shutil
import subprocess

import pytest

from support.paths import ROOT

try:
    import tomllib
except ImportError:   # Python 3.10
    import tomli as tomllib

PATCHES = sorted((ROOT / "tools" / "vendor").glob("*/patches/*.patch"))

pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git applies the patches")


def test_there_are_patches():
    assert {p.parent.parent.name for p in PATCHES} >= {"hackrf", "extio"}


@pytest.mark.parametrize("patch", PATCHES, ids=lambda p: f"{p.parent.parent.name}/{p.name}")
def test_a_patch_is_in_its_snapshot(patch):
    """Undoing it applies: the snapshot was written with it (`tools/vendor.py snapshot`), and its PROVENANCE says so"""
    recipe = tomllib.loads((patch.parent.parent / "vendor.toml").read_text())
    dest = ROOT / recipe["dest"]
    undone = subprocess.run(["git", "apply", "-R", "--check", "-p1", str(patch)], cwd=dest, capture_output=True, text=True)
    assert undone.returncode == 0, undone.stderr
    assert patch.name in (dest / "PROVENANCE").read_text()
