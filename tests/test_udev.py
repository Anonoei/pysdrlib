"""`pysdrlib udev`: the USB rules radios need"""
import re
from pathlib import Path

import pytest

from pysdrlib import cli, udev

SRC = Path(udev.__file__).parent


def test_every_rule_a_driver_page_gives_is_in_the_file():
    given = {line for f in SRC.glob("*/__init__.py") for line in f.read_text().splitlines()
             if line.startswith('SUBSYSTEM=="usb"')}
    assert given and given <= set(udev.rules().splitlines())


def test_a_group_replaces_the_logged_in_user():
    text = udev.rules("plugdev")
    assert 'GROUP="plugdev"' in text and "uaccess" not in text


def test_the_command_prints_them(capsys):
    with pytest.raises(SystemExit) as exit:
        cli.main(["udev"])
    assert exit.value.code == 0 and capsys.readouterr().out == udev.rules()


class Args:
    def __init__(self, install=True, group=None):
        self.install, self.group = install, group


def test_install_writes_the_file_and_reloads(tmp_path, monkeypatch, capsys):
    ran = []
    monkeypatch.setattr(udev.subprocess, "run", lambda cmd, **kw: ran.append(cmd[1]))
    monkeypatch.setattr(udev.sys, "platform", "linux")
    assert udev.run(Args(), tmp_path / "60.rules") == 0
    assert (tmp_path / "60.rules").read_text() == udev.rules() and ran == ["control", "trigger"]


def test_without_root_it_says_how(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(udev.sys, "platform", "linux")
    monkeypatch.setattr(udev.subprocess, "run", lambda *a, **k: pytest.fail("nothing written, nothing to reload"))
    assert udev.run(Args(), tmp_path / "no" / "such" / "60.rules") == 1
    assert "sudo tee" in capsys.readouterr().err


def test_a_group_name_cannot_inject_rules(capsys):
    assert udev.run(Args(install=False, group='x", MODE="0666')) == 2
