"""Where UHD finds a B2xx's images, and what pysdrlib.images fetches for it (skipped without libuhd, which importing
the driver loads)"""
import pytest

pytest.importorskip("pysdrlib.uhd", exc_type=ImportError)

from test_images import cache, server  # noqa: F401  (fixtures: a cache of its own, and downloads from memory)

from pysdrlib import cli, images
from pysdrlib.uhd import images as uhd_images


@pytest.fixture(autouse=True)
def no_system_images(monkeypatch):
    monkeypatch.setattr(uhd_images, "SYSTEM_DIRS", ())
    monkeypatch.delenv("PYSDRLIB_SET_UHD_IMAGES_DIR", raising=False)


def test_with_no_names_it_fetches_what_is_attached(server, monkeypatch, capsys, tmp_path):
    from pysdrlib import devices
    monkeypatch.setattr(images, "_USB", tmp_path)     # (a USB tree to look at, also where there is no sysfs)
    monkeypatch.setattr(images, "usb_attached", lambda vendor, product=None: vendor == "2500")
    monkeypatch.setattr(devices, "find", lambda name: [devices.DeviceInfo("uhd", "x", extra={"product": "B206mini"})])
    with pytest.raises(SystemExit) as exit:
        cli.main(["images"])
    assert exit.value.code == 0
    assert images.have("fw") and images.have("b205mini") and not images.have("b210")
    assert "ready: fw, b205mini" in capsys.readouterr().out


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
