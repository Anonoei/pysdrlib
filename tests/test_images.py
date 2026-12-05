"""pysdrlib.images: fetching and installing FPGA and firmware images (no network: downloads are faked)"""
import hashlib
import io
import re
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from pysdrlib import cli, images
from pysdrlib.uhd import images as uhd_images


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("PYSDRLIB_CACHE", str(tmp_path / "cache"))
    for name in ("PYSDRLIB_IMAGES", "UHD_IMAGES_DIR", "BLADERF_SEARCH_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(uhd_images, "SYSTEM_DIRS", ())
    monkeypatch.setattr(uhd_images, "_ours", None)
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
    for key, image in images.IMAGES.items():
        if image.url.endswith(".zip"):
            data = zipped(**{f: f.encode() for f in image.files}, **{"extra.rpt": b"x", "../escape": b"x"})
        else:
            data = image.files[0].encode()
        served[image.url] = data
        monkeypatch.setitem(images.IMAGES, key, replace(image, sha256=hashlib.sha256(data).hexdigest()))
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
    monkeypatch.setitem(images.IMAGES, "xA4", replace(images.IMAGES["xA4"], sha256="0" * 64))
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
    assert re.search(r"uhd\s+fw\s+missing", out) and re.search(r"uhd\s+b210\s+/", out)
    assert run("--all") == 0 and all(images.have(n) for n in images.IMAGES)
    assert run("nothing") == 1


def test_with_no_names_it_fetches_what_is_attached(server, monkeypatch, capsys):
    from pysdrlib import devices
    monkeypatch.setattr(images, "usb_attached", lambda vendor, product=None: vendor == "2500")
    monkeypatch.setattr(devices, "find", lambda name: [devices.DeviceInfo("uhd", "x", extra={"product": "B206mini"})])
    with pytest.raises(SystemExit) as exit:
        cli.main(["images"])
    assert exit.value.code == 0
    assert images.have("fw") and images.have("b205mini") and not images.have("b210")
    assert "ready: fw, b205mini" in capsys.readouterr().out


def test_usb_ids_are_read_from_sysfs(tmp_path):
    (tmp_path / "1-1").mkdir()
    (tmp_path / "1-1" / "idVendor").write_text("2500\n")
    (tmp_path / "1-1" / "idProduct").write_text("0020\n")
    assert images.usb_attached("2500", root=tmp_path) and images.usb_attached("2500", "0020", root=tmp_path)
    assert not images.usb_attached("2cf0", root=tmp_path) and not images.usb_attached("2500", "0021", root=tmp_path)


class _Lib:
    """The UHD extension, finding one B210 once its firmware can be loaded"""
    class uhd:
        @staticmethod
        def find(query):
            return [{"product": "B210", "serial": "A1"}]


def test_auto_fetches_the_firmware_then_that_models_fpga(server, monkeypatch):
    monkeypatch.setenv("PYSDRLIB_IMAGES", "auto")
    assert uhd_images.prepare(_Lib, "serial=A1") == images.directory("uhd")
    assert images.have("fw") and images.have("b210") and not images.have("b200")


def test_the_cache_beats_the_system_and_the_users_directory_beats_both(tmp_path, monkeypatch):
    def put(directory, *names):
        directory.mkdir(parents=True, exist_ok=True)
        for name in names:
            (directory / name).write_bytes(b"x")
        return directory
    system = put(tmp_path / "system", "usrp_b200_fw.hex", "usrp_b210_fpga.bin", "usrp_b200_fpga.bin")
    monkeypatch.setattr(uhd_images, "SYSTEM_DIRS", (system,))
    cache = put(images.directory("uhd"), "usrp_b200_fw.hex", "usrp_b210_fpga.bin")
    assert uhd_images.configure("b210") == cache
    assert uhd_images.configure("b200") == system   # the cache has no B200 image: not a directory to use for one
    mine = put(tmp_path / "mine", "usrp_b200_fw.hex", "usrp_b210_fpga.bin")
    monkeypatch.setenv("UHD_IMAGES_DIR", str(mine))
    assert uhd_images.configure("b210") == mine


def test_the_images_are_those_of_the_vendored_uhd():
    sources = Path(__file__).parent.parent / "src" / "pysdrlib" / "uhd" / "vendor" / "sources.cmake"
    if not sources.exists():
        pytest.skip("no UHD snapshot")
    assert re.search(r'VENDOR_VERSION "([^"]+)"', sources.read_text())[1] == images.UHD_VERSION, \
        "update pysdrlib/images.py from the new release's images/manifest.txt"
