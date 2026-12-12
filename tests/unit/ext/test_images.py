"""pysdrlib.images: fetching and installing FPGA and firmware images (no network: downloads are faked)"""
import hashlib
import io
import re
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from pysdrlib import cli, images
from support.paths import ROOT as REPO


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("PYSDRLIB_CACHE", str(tmp_path / "cache"))
    for name in ("PYSDRLIB_IMAGES", "UHD_IMAGES_DIR", "BLADERF_SEARCH_DIR"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "cache"


def zipped(**files):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return data.getvalue()


@pytest.fixture
def server(monkeypatch):
    """Every image served from memory, with its hash pinned to what is served; the URLs asked for"""
    served, asked = {}, []
    for key, image in images._IMAGES.items():
        if image.url.endswith(".zip"):
            data = zipped(**{f: f.encode() for f in image.files}, **{"extra.rpt": b"x", "../escape": b"x"})
        else:
            data = image.files[0].encode()
        served[image.url] = data
        monkeypatch.setitem(images._IMAGES, key, replace(image, sha256=hashlib.sha256(data).hexdigest()))
    monkeypatch.setattr(images, "_download", lambda url, show=None: asked.append(url) or served[url])
    return asked


def test_a_fetch_unpacks_only_the_files_expected_and_only_once(server, cache, tmp_path):
    target = images.fetch("fw")
    assert target == cache / "uhd" / "images"
    assert sorted(p.name for p in target.iterdir()) == ["usrp_b200_bl.img", "usrp_b200_fw.hex"]
    assert not list(tmp_path.rglob("escape"))
    images.fetch("fw")
    assert len(server) == 1 and images.have("fw")
    images.fetch("fw", force=True)
    assert len(server) == 2


def test_a_file_that_is_not_the_pinned_one_is_refused(server, monkeypatch):
    monkeypatch.setitem(images._IMAGES, "xA4", replace(images._IMAGES["xA4"], sha256="0" * 64))
    with pytest.raises(RuntimeError, match="not the file expected"):
        images.fetch("xA4")
    assert not images.have("xA4")


def test_no_network_says_what_to_do(monkeypatch):
    def offline(url, show=None):
        raise OSError("unreachable")
    monkeypatch.setattr(images, "_download", offline)
    with pytest.raises(RuntimeError, match="--from"):
        images.fetch("b210")


def test_your_own_files_zips_and_directories_install(tmp_path):
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "usrp_b210_fpga.bin").write_bytes(b"custom")
    (mine / "notes.txt").write_bytes(b"x")
    (mine / "fw.zip").write_bytes(zipped(**{"dir/usrp_b200_fw.hex": b"fw"}))
    assert sorted(images.install(mine)) == ["usrp_b200_fw.hex", "usrp_b210_fpga.bin"]
    assert images.have("b210") and (images.directory("uhd") / "usrp_b200_fw.hex").read_bytes() == b"fw"
    with pytest.raises(RuntimeError, match="no image"):
        images.install(mine / "notes.txt")
    with pytest.raises(RuntimeError, match="no such"):
        images.install(mine / "nothing")


def test_the_command(server, capsys):
    def run(*args):
        with pytest.raises(SystemExit) as exit:
            cli.main(["images", *args])
        return exit.value.code
    assert run("bladerf") == 0 and len(server) == 3
    assert run("b210") == 0 and images.have("b210")
    assert run("--list") == 0
    out = capsys.readouterr().out
    assert re.search(r"uhd\s+fw\s+missing", out) and re.search(r"uhd\s+b210\s+" + re.escape(str(images.directory("uhd"))), out)
    assert run("--all") == 0 and all(images.have(n) for n in images._IMAGES)
    assert run("nothing") == 1


def test_usb_ids_are_read_from_sysfs(tmp_path):
    (tmp_path / "1-1").mkdir()
    (tmp_path / "1-1" / "idVendor").write_text("2500\n")
    (tmp_path / "1-1" / "idProduct").write_text("0020\n")
    assert images.usb_attached("2500", root=tmp_path) and images.usb_attached("2500", "0020", root=tmp_path)
    assert not images.usb_attached("2cf0", root=tmp_path) and not images.usb_attached("2500", "0021", root=tmp_path)


def test_the_images_are_those_of_the_vendored_uhd():
    sources = REPO / "src" / "pysdrlib" / "uhd" / "vendor" / "sources.cmake"
    if not sources.exists():
        pytest.skip("no UHD snapshot")
    assert re.search(r'VENDOR_VERSION "([^"]+)"', sources.read_text())[1] == images.UHD_VERSION, \
        "update pysdrlib/images.py from the new release's images/manifest.txt"


@pytest.mark.parametrize("value, on", [("auto", True), ("1", True), ("YES", True), ("true", True), ("on", True),
                                       ("", False), ("0", False), ("no", False), ("false", False)])
def test_one_rule_says_a_variable_is_on(monkeypatch, value, on):
    """PYSDRLIB_IMAGES=1 as PYSDRLIB_BUILD=1 (pysdrlib._env)"""
    monkeypatch.setenv("PYSDRLIB_IMAGES", value)
    assert images.auto() is on
