"""`pysdrlib update`: asks pip what the latest release is and installs it. No test reaches pip or the network"""
import json
from types import SimpleNamespace

import pytest

import pysdrlib
from pysdrlib import _update, cli

NOW = pysdrlib.__version__


class Pip:
    """Stands in for subprocess.run: `latest` is the release the index has, None for the installed one"""
    def __init__(self, latest=None, fail=None):
        self.latest, self.fail, self.calls = latest, fail, []

    def __call__(self, command, **kwargs):
        self.calls.append(command)
        step = "check" if "--dry-run" in command else "build" if "build" in command else "install"
        if step == self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: no network\n")
        would = [{"metadata": {"name": "pysdrlib", "version": self.latest}}] if self.latest else []
        return SimpleNamespace(returncode=0, stdout=json.dumps({"install": would}), stderr="")


@pytest.fixture
def install(monkeypatch):
    """As installed from the package index, without the extras; returns a function to set up pip"""
    monkeypatch.setattr(_update, "_installed_from_source", lambda: None)
    monkeypatch.setattr(_update, "_extras", lambda: "")

    def pip(**kwargs):
        fake = Pip(**kwargs)
        monkeypatch.setattr(_update.subprocess, "run", fake)
        return fake
    return pip


def update():
    with pytest.raises(SystemExit) as done:
        cli.main(["update"])
    return done.value.code


def test_says_when_it_is_the_latest(install, capsys):
    pip = install()
    assert update() == 0
    assert f"pysdrlib {NOW} is already the latest version" in capsys.readouterr().out
    assert len(pip.calls) == 1   # asked, installed nothing


def test_installs_the_latest_then_shows_the_libraries(install, capsys):
    pip = install(latest="99.0.0")
    assert update() == 0
    _, installing, status = pip.calls
    assert installing[1:4] == ["-m", "pip", "install"] and "pysdrlib==99.0.0" in installing
    assert status[1:] == ["-m", "pysdrlib", "build"]   # in a new process: the new version says what is stale
    out = capsys.readouterr().out
    assert f"updated pysdrlib {NOW} -> 99.0.0" in out and "restart" in out


def test_keeps_the_extras(install, monkeypatch):
    pip = install(latest="99.0.0")
    monkeypatch.setattr(_update, "_extras", lambda: "[remote]")
    assert update() == 0
    assert "pysdrlib[remote]==99.0.0" in pip.calls[1]


@pytest.mark.parametrize("step", ["check", "install"])
def test_reports_what_pip_said(install, capsys, step):
    pip = install(latest="99.0.0", fail=step)
    assert update() == 1
    assert pip.calls[-1][1:3] == ["-m", "pip"]   # stopped there
    captured = capsys.readouterr()
    assert "error:" in captured.err and "updated pysdrlib" not in captured.out
    if step == "check":   # captured from pip, so it is ours to show (installing prints its own)
        assert "no network" in captured.err


def test_leaves_a_source_install_alone(install, monkeypatch, capsys):
    pip = install(latest="99.0.0")
    monkeypatch.setattr(_update, "_installed_from_source", lambda: "file:///src/pysdrlib")
    assert update() == 1
    assert not pip.calls
    assert "file:///src/pysdrlib" in capsys.readouterr().err


@pytest.mark.parametrize("direct_url, expected", [
    (None, None),                                                                 # from a package index
    ('{"url": "file:///src/pysdrlib", "dir_info": {"editable": true}}', "file:///src/pysdrlib"),
    ('{"url": "https://github.com/anonoei/pysdrlib", "vcs_info": {}}', "https://github.com/anonoei/pysdrlib"),
])
def test_a_source_install_is_told_by_its_direct_url(monkeypatch, direct_url, expected):
    dist = SimpleNamespace(read_text=lambda name: direct_url,
                           locate_file=lambda name: _update.Path(pysdrlib.__file__).parent.parent / name)
    monkeypatch.setattr(_update.metadata, "distribution", lambda name: dist)
    assert _update._installed_from_source() == expected


def test_an_uninstalled_copy_is_a_source_install(monkeypatch, tmp_path):
    """pysdrlib on PYTHONPATH, with or without another copy installed: pip would not change what is imported"""
    here = str(_update.Path(pysdrlib.__file__).parent)

    def missing(name):
        raise _update.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(_update.metadata, "distribution", missing)
    assert _update._installed_from_source() == here
    other = SimpleNamespace(read_text=lambda name: None, locate_file=lambda name: tmp_path / name)
    monkeypatch.setattr(_update.metadata, "distribution", lambda name: other)
    assert _update._installed_from_source() == here
