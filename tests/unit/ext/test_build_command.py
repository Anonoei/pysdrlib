"""`pysdrlib build` (pysdrlib/_ext/build.py): build the vendor libraries drivers need, on request"""
import argparse
import subprocess
import sys
from pathlib import Path

import pytest

from pysdrlib import devices
from pysdrlib._ext import build, utils


compile_extensions = build.compile_extensions   # the real one: the tests here and elsewhere must not compile


@pytest.fixture(autouse=True)
def compiled(monkeypatch):
    """Compiling recorded instead of done: [(checkout, force)]"""
    made = []
    monkeypatch.setattr(build, "compile_extensions", lambda root, force=False: made.append((root, force)) or True)
    return made


@pytest.fixture
def libs(monkeypatch):
    """Every library missing, and building recorded instead of done"""
    made = {}
    for driver, lib in build.libraries().items():
        monkeypatch.setattr(lib, "locate", lambda: None)
        monkeypatch.setattr(lib, "available", lambda: False)
        monkeypatch.setattr(lib, "build", lambda driver=driver, lib=lib: made.setdefault(driver, Path("/built") / lib.files[0]))
    return made


def args(*drivers, all=False, force=False):
    return argparse.Namespace(drivers=list(drivers), all=all, force=force)


def test_every_driver_with_a_vendor_library_is_listed():
    assert {"hackrf", "rtl_sdr", "uhd", "extio"} <= set(build.libraries())
    assert all(lib.driver == driver for driver, lib in build.libraries().items())


def test_with_nothing_asked_it_says_where_each_stands_and_builds_nothing(libs, capsys):
    assert build.run(args()) == 0
    out = capsys.readouterr().out
    assert not libs and "missing: run `pysdrlib build uhd` (takes a minute or more)" in out and "hackrf" in out


def test_in_a_checkout_the_extensions_are_compiled_first(libs, compiled):
    root = build.source_checkout()
    assert (root / "csrc" / "pysdrlib_native" / "samples").is_dir()   # (the tests run from one)
    assert build.run(args()) == 0 and build.run(args("hackrf", force=True)) == 0
    assert compiled == [(root, False), (root, True)]


def test_an_installed_package_has_nothing_to_compile(libs, compiled, monkeypatch):
    monkeypatch.setattr(build, "source_checkout", lambda: None)
    assert build.run(args("hackrf")) == 0 and not compiled and list(libs) == ["hackrf"]


def test_extensions_that_do_not_compile_stop_it(libs, monkeypatch, capsys):
    monkeypatch.setattr(build, "compile_extensions", lambda root, force=False: False)
    assert build.run(args("hackrf")) == 1 and not libs
    assert "did not compile" in capsys.readouterr().err


def test_compiling_runs_setup_pys_build_ext_in_the_checkout(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(build.subprocess, "run", lambda command, **kw: ran.append((command, kw)) or argparse.Namespace(returncode=0))
    assert compile_extensions(tmp_path, force=True)
    command, kw = ran[-1]
    assert command[1:] == ["setup.py", "-q", "build_ext", "-i", "-f"] and kw["cwd"] == tmp_path and kw["stdout"] == 2


def test_a_driver_named_is_built(libs, capsys):
    assert build.run(args("hackrf")) == 0
    assert list(libs) == ["hackrf"] and "hackrf: built /built" in capsys.readouterr().out.replace("\\", "/")


def test_all_builds_what_is_missing_and_leaves_what_is_there(libs, monkeypatch, capsys):
    lib = build.libraries()["rtl_sdr"]
    monkeypatch.setattr(lib, "locate", lambda: ("system", "librtlsdr.so.0"))
    assert build.run(args(all=True)) == 0
    assert "rtl_sdr" not in libs and set(libs) == set(build.libraries()) - {"rtl_sdr"}
    assert "rtl_sdr: already available (system: librtlsdr.so.0)" in capsys.readouterr().out


def test_force_builds_again_and_says_which_library_is_still_loaded(libs, monkeypatch, capsys):
    lib = build.libraries()["hackrf"]
    monkeypatch.setattr(lib, "locate", lambda: ("system", "libhackrf.so.0"))
    assert build.run(args("hackrf", force=True)) == 0
    out = capsys.readouterr().out
    assert "hackrf" in libs and "still the one that gets loaded" in out


def test_a_driver_that_does_not_exist_is_an_error(libs, capsys):
    assert build.run(args("nosuch")) == 2
    assert "have: " in capsys.readouterr().err and not libs


def test_a_failed_build_says_why_and_the_others_still_go(libs, monkeypatch, capsys):
    def fail():
        raise RuntimeError("install cmake please")
    monkeypatch.setattr(build.libraries()["hackrf"], "build", fail)
    assert build.run(args("hackrf", "uhd")) == 1
    assert "install cmake please" in capsys.readouterr().err and list(libs) == ["uhd"]


def without_pyzmq(*argv):
    """The `pysdrlib` command in a fresh interpreter where pyzmq can't be imported. (In this one `pysdrlib.remote` is
    imported already, which is how a command that needed it went unnoticed.)"""
    code = ("import sys; sys.modules['zmq'] = None; from pysdrlib._ext import build; build.source_checkout = lambda: None; "
            "from pysdrlib.cli import main; main(sys.argv[1:])")
    return subprocess.run([sys.executable, "-c", code, *argv], capture_output=True, text=True, timeout=120)


def test_the_command_needs_no_pyzmq():
    done = without_pyzmq("build")
    assert done.returncode == 0, done.stderr
    assert "hackrf" in done.stdout
    assert without_pyzmq("--help").returncode == 0


@pytest.mark.parametrize("argv", [("server", "--bind", "tcp://127.0.0.1:0"), ("client", "tcp://127.0.0.1:1", "list"),
                                  ("discover",), ("relay", "tcp://127.0.0.1:1", "x")])
def test_a_remote_command_without_pyzmq_says_what_to_install(argv):
    done = without_pyzmq(*argv)
    assert done.returncode == 1 and "pip install pysdrlib[remote]" in done.stderr and "Traceback" not in done.stderr


class TestFindBuilding:
    """`find()` does not build; `find(build=True)` does, now"""
    def test_find_leaves_a_missing_library_alone(self, libs):
        assert devices._library_ready("uhd", build=False) is False and not libs

    def test_find_with_build_builds_it(self, monkeypatch):
        lib = build.libraries()["uhd"]
        loaded = []
        monkeypatch.setattr(lib, "available", lambda: False)
        monkeypatch.setattr(lib, "load", lambda build=None: loaded.append(build) or "built")
        assert devices._library_ready("uhd", build=True) is True and loaded == [True]

    def test_a_build_that_fails_just_leaves_the_driver_out(self, monkeypatch):
        lib = build.libraries()["uhd"]
        def fail(build=None):
            raise RuntimeError("no cmake")
        monkeypatch.setattr(lib, "available", lambda: False)
        monkeypatch.setattr(lib, "load", fail)
        assert devices._library_ready("uhd", build=True) is False


class TestJobs:
    """A build never starts more compilers than the machine can hold: `cmake --build --parallel` with no number is
    `make -j`, unlimited, which ran a 2 GiB machine out of memory building UHD"""
    @pytest.fixture
    def machine(self, monkeypatch):
        monkeypatch.delenv("CMAKE_BUILD_PARALLEL_LEVEL", raising=False)
        def set_(cpus, gib):
            monkeypatch.setattr(utils.os, "sched_getaffinity", lambda pid: set(range(cpus)), raising=False)
            monkeypatch.setattr(utils, "available_memory", lambda: None if gib is None else int(gib * 2**30))
        return set_

    @pytest.mark.parametrize("cpus, gib, jobs", [(48, 1.8, 1), (48, 0.2, 1), (48, 8, 8), (4, 64, 4), (6, None, 6)])
    def test_as_many_as_processors_and_memory_allow(self, machine, cpus, gib, jobs):
        machine(cpus, gib)
        assert utils.build_jobs() == jobs

    def test_the_environment_says_otherwise(self, machine, monkeypatch):
        machine(48, 1)
        monkeypatch.setenv("CMAKE_BUILD_PARALLEL_LEVEL", "3")
        assert utils.build_jobs() == 3
        for useless in ("", "0", "many"):
            monkeypatch.setenv("CMAKE_BUILD_PARALLEL_LEVEL", useless)
            assert utils.build_jobs() == 1

    def test_the_build_is_given_a_number(self, machine, monkeypatch, tmp_path):
        machine(48, 2.5)
        (tmp_path / "CMakeLists.txt").write_text("")
        commands = []
        monkeypatch.setattr(utils.shutil, "which", lambda name: "cmake")
        monkeypatch.setattr(utils.subprocess, "check_call", lambda cmd, **kw: commands.append((cmd, kw)))
        monkeypatch.setenv("PYSDRLIB_CACHE", str(tmp_path / "cache"))
        monkeypatch.setattr(utils, "PATH_LIB", tmp_path / "cache")
        lib = utils.VendorLibrary("nothing", tmp_path, ("libnothing.so",), "help")
        with pytest.raises(RuntimeError, match="produced no library"):   # nothing was really built
            lib.build()
        compile_ = next(c for c, _ in commands if "--build" in c)
        assert compile_[compile_.index("--parallel") + 1] == "2"
        assert all(kw.get("stdout") == 2 for _, kw in commands)   # the build's output on stderr: stdout is the program's

    def test_a_containers_limit_counts(self, monkeypatch, tmp_path):
        (tmp_path / "meminfo").write_text("MemTotal: 99 kB\nMemAvailable: 8388608 kB\n")
        monkeypatch.setattr(utils, "MEMINFO", tmp_path / "meminfo")
        monkeypatch.setattr(utils, "CGROUP", tmp_path)
        monkeypatch.setattr(utils, "CGROUP_SELF", tmp_path / "self")   # not there: the root group's limit
        assert utils.available_memory() == 8 * 2**30
        (tmp_path / "memory.max").write_text("max\n")
        (tmp_path / "memory.current").write_text("1000\n")
        assert utils.available_memory() == 8 * 2**30
        (tmp_path / "memory.max").write_text(f"{3 * 2**30}\n")
        (tmp_path / "memory.current").write_text(f"{2**30}\n")
        assert utils.available_memory() == 2 * 2**30

    @pytest.fixture
    def groups(self, monkeypatch, tmp_path):
        """A machine with 64 GiB free; returns a writer of control group files: group(path, name=content...)"""
        (tmp_path / "meminfo").write_text(f"MemAvailable: {64 * 2**20} kB\n")
        monkeypatch.setattr(utils, "MEMINFO", tmp_path / "meminfo")
        monkeypatch.setattr(utils, "CGROUP", tmp_path / "cgroup")
        monkeypatch.setattr(utils, "CGROUP_SELF", tmp_path / "self")
        def group(path, files):
            directory = tmp_path / "cgroup" / path
            directory.mkdir(parents=True, exist_ok=True)
            for name, content in files.items():
                (directory / name).write_text(f"{content}\n")
        return group

    def test_a_systemd_units_limit_counts(self, groups, tmp_path):
        """Outside a container the limit is on the process's own group, or one above it, not on the root"""
        (tmp_path / "self").write_text("0::/system.slice/run-1.scope\n")
        groups("system.slice/run-1.scope", {"memory.max": 4 * 2**30, "memory.current": 2**30})
        assert utils.available_memory() == 3 * 2**30
        groups("system.slice", {"memory.max": 8 * 2**30, "memory.current": 7 * 2**30})   # the tighter one, above
        assert utils.available_memory() == 2**30

    def test_file_cache_can_be_had_back(self, groups, tmp_path):
        (tmp_path / "self").write_text("0::/a\n")
        groups("a", {"memory.max": 4 * 2**30, "memory.current": 3 * 2**30,
                     "memory.stat": f"anon {2**30}\ninactive_file {2**30}\nactive_file {2**30}"})
        assert utils.available_memory() == 3 * 2**30

    def test_cgroup_v1(self, groups, tmp_path):
        (tmp_path / "self").write_text("5:cpu:/x\n4:memory:/docker/abc\n")
        groups("memory", {"memory.limit_in_bytes": 4 * 2**30, "memory.usage_in_bytes": 2 * 2**30,   # a container sees its own as the root
                          "memory.stat": f"total_inactive_file {2**30}"})
        assert utils.available_memory() == 3 * 2**30

    def test_this_machine_can_be_asked(self):
        assert utils.available_memory() is None or utils.available_memory() > 0
        assert utils.build_jobs() >= 1
