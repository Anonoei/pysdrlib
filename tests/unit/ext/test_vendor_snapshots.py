"""The vendored snapshots can be compiled from what is in them: a header the snapshot carries is on the include path, not
borrowed from whatever the build machine has installed. And the tool that makes them destroys nothing by failing"""
import importlib.util
import re
from pathlib import Path

import pytest
from support.paths import ROOT as REPO

ROOT = REPO
UHD = ROOT / "src" / "pysdrlib" / "uhd" / "vendor"


def include_dirs():
    """The snapshot's own include directories of the `uhd` target, as the build files list them"""
    listed = re.search(r"set\(UHD_INCLUDE_DIRS(.*?)\n\)", (UHD / "sources.cmake").read_text(), re.S).group(1)
    used = re.findall(r"^target_include_directories\(uhd PRIVATE(.*?)\)", (UHD / "CMakeLists.txt").read_text(), re.S | re.M)
    return [UHD / d for text in (listed, *used) for d in re.findall(r"\$\{UHD_SNAPSHOT\}/([^\s)]+)", text)]


def test_every_uhd_header_the_snapshot_carries_is_found_in_it():
    if not (UHD / "sources.cmake").exists():
        pytest.skip("no UHD snapshot")
    dirs = include_dirs()
    assert dirs
    wanted = {name for f in UHD.rglob("*") if f.suffix in (".cpp", ".hpp", ".c", ".h", ".ipp")
              for name in re.findall(r'^\s*#\s*include\s*[<"](uhd/[^>"]+)[>"]', f.read_text(errors="replace"), re.M)}
    carried = {p.as_posix()[p.as_posix().rindex("/uhd/") + 1:]: p for p in UHD.rglob("*")
               if p.is_file() and "/include/uhd/" in p.as_posix()}
    unreachable = sorted(n for n in wanted & set(carried) if not any((d / n).is_file() for d in dirs))
    assert "uhd/version.hpp" in wanted
    assert not unreachable, f"in the snapshot but on no include path: {unreachable}"


def test_the_recipe_and_its_snapshot_have_the_same_build_file():
    for recipe in sorted((ROOT / "tools" / "vendor").glob("*/CMakeLists.txt")):
        copy = ROOT / "src" / "pysdrlib" / recipe.parent.name / "vendor" / "CMakeLists.txt"
        assert copy.read_bytes() == recipe.read_bytes(), f"{copy} differs from {recipe}: edit the recipe and copy it"


def test_the_recipe_and_its_snapshot_have_the_same_shim():
    files = lambda folder: {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}
    for recipe in sorted((ROOT / "tools" / "vendor").glob("*/shim")):
        copy = ROOT / "src" / "pysdrlib" / recipe.parent.name / "vendor" / "shim"
        assert files(copy) == files(recipe), f"{copy} differs from {recipe}: edit the recipe and copy it"


def vendor_tool():
    spec = importlib.util.spec_from_file_location("vendor_tool", ROOT / "tools" / "vendor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(not (ROOT / "tools" / "vendor.py").exists(), reason="tools/ is only in a source checkout")
class TestReplacingASnapshot:
    """`tools/vendor.py snapshot` replaces its output directory whole, and only with a whole snapshot"""

    @pytest.fixture
    def tool(self):
        return vendor_tool()

    @pytest.fixture
    def upstream(self, tmp_path):
        (tmp_path / "upstream").mkdir()
        (tmp_path / "upstream" / "COPYING").write_text("licence")
        return tmp_path / "upstream"

    def snapshot(self, tool, tmp_path, upstream, out, include=("COPYING",)):
        cfg = {"include": list(include), "repo": "a/b", "ref": "1", "name": "x", "folder": tmp_path}
        tool.snapshot_copy(cfg, upstream, out, "digest")

    def test_a_directory_that_is_not_a_snapshot_is_left_alone(self, tool, upstream, tmp_path):
        out = tmp_path / "work"
        out.mkdir()
        (out / "notes.txt").write_text("keep")
        with pytest.raises(SystemExit, match="PROVENANCE"):
            self.snapshot(tool, tmp_path, upstream, out)
        assert [p.name for p in out.iterdir()] == ["notes.txt"]

    def test_a_snapshot_that_fails_leaves_the_old_one(self, tool, upstream, tmp_path):
        out = tmp_path / "vendor"
        self.snapshot(tool, tmp_path, upstream, out)
        with pytest.raises(SystemExit, match="nothing in the upstream tree"):
            self.snapshot(tool, tmp_path, upstream, out, include=("COPYING", "AUTHORS"))
        assert sorted(p.name for p in out.iterdir()) == ["COPYING", "PROVENANCE"]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["upstream", "vendor"]   # nothing left over

    def test_an_old_snapshot_is_replaced_whole(self, tool, upstream, tmp_path):
        out = tmp_path / "vendor"
        out.mkdir()
        (out / "PROVENANCE").write_text("old")
        (out / "gone.c").write_text("old")
        self.snapshot(tool, tmp_path, upstream, out)
        assert sorted(p.name for p in out.iterdir()) == ["COPYING", "PROVENANCE"]

    def test_an_empty_directory_will_do(self, tool, upstream, tmp_path):
        (tmp_path / "new").mkdir()
        self.snapshot(tool, tmp_path, upstream, tmp_path / "new")
        assert (tmp_path / "new" / "COPYING").is_file()
