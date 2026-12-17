"""The release image (docker/Dockerfile) installs this release: bumpver doesn't write it, as between releases the
version is a .devN that PyPI doesn't have"""
import re
from pathlib import Path

import pysdrlib

DOCKERFILE = Path(__file__).parents[3] / "docker" / "Dockerfile"


def test_the_release_image_installs_this_release():
    text = DOCKERFILE.read_text()
    assert re.findall(r'"pysdrlib\[remote\]==\$PYSDRLIB_VERSION"', text), "docker/Dockerfile installs PYSDRLIB_VERSION"
    pinned = re.findall(r"^ARG PYSDRLIB_VERSION=(\S+)$", text, re.M)
    assert len(pinned) == 1, "docker/Dockerfile defaults one pysdrlib release"
    assert re.fullmatch(r"\d+\.\d+\.\d+", pinned[0]), f"docker/Dockerfile pins {pinned[0]}, which is not a release"
    if "dev" not in pysdrlib.__version__:
        assert pinned[0] == pysdrlib.__version__, \
            f"docker/Dockerfile installs {pinned[0]}: change it to this release, {pysdrlib.__version__}"
