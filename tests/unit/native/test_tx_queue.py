"""The C++ transmit queue every native driver counts underruns with (hardware_tx.hpp), compiled on its own"""
import shutil
import subprocess
from pathlib import Path

import pytest
from support.paths import ROOT as REPO

INCLUDE = REPO / "csrc" / "pysdrlib_native" / "include"
CXX = shutil.which("g++") or shutil.which("clang++")

MAIN = r"""
#include <cstdio>
#include "hardware_tx.hpp"
int main() {
    hw::TxQueue tx;
    tx.configure(16);
    tx.open();
    tx.note_underrun(100);                       // before anything was written: the stream's start
    const auto before = tx.stats().underruns;
    hw::cfloat x[4] = {};
    tx.write(x, 4, 0.0);
    tx.read(x, 4, 0.0);
    tx.note_underrun(7);                         // the writer fell behind
    std::printf("%d %d", int(before), int(tx.stats().underruns));
}
"""

@pytest.mark.skipif(CXX is None, reason="needs a C++ compiler")
def test_silence_before_the_first_write_is_not_an_underrun(tmp_path):
    (tmp_path / "main.cpp").write_text(MAIN)
    exe = tmp_path / "main"
    subprocess.run([CXX, "-std=c++17", "-pthread", f"-I{INCLUDE}", str(tmp_path / "main.cpp"), "-o", str(exe)], check=True)
    assert subprocess.run([str(exe)], capture_output=True, text=True, check=True).stdout == "0 7"
