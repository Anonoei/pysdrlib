#!/usr/bin/env python
"""Build the vendor libraries a wheel carries, into src/pysdrlib/_libs/ (a release tool, never shipped)

    python tools/bundle.py                 # every library
    python tools/bundle.py hackrf extio    # some drivers'
    python tools/bundle.py --work DIR      # where to download and build (kept, and reused)

cibuildwheel runs it before building the wheels. Each library is built by the recipe `pysdrlib build` uses, from the
vendored sources, with libusb, FFTW and Boost built here from the pinned sources below and linked in statically, their
symbols hidden: a bundled library needs only what every Linux has (checked), and cannot clash with the host's libusb.

Needs a C and C++ compiler, make, cmake >= 3.24, pkg-config and patch. libusb is built without libudev (it finds
hotplugged radios through netlink).

On Windows the dependencies come from vcpkg instead (VCPKG_ROOT, or VCPKG_INSTALLATION_ROOT as GitHub's runners set),
linked statically; each DLL's import library is kept beside it for setup.py to link the extension against. The RX-888
is left out there: its driver goes through Cypress's USB driver, and pysdrlib's wrapper is not ported to it.
"""
import argparse
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "src" / "pysdrlib" / "_libs"

SOURCES = {   # name: (URL, sha256, licence files in it)
    "libusb": ("https://github.com/libusb/libusb/releases/download/v1.0.27/libusb-1.0.27.tar.bz2",
               "ffaa41d741a8a3bee244ac8e54a72ea05bf2879663c098c82fc5757853441575", ("COPYING",)),
    "fftw": ("https://www.fftw.org/fftw-3.3.10.tar.gz",
             "56c932549852cddcfafdab3820b0200c7742675be92179e59e6215b340e26467", ("COPYING", "COPYRIGHT")),
    "boost": ("https://archives.boost.io/release/1.86.0/source/boost_1_86_0.tar.bz2",
              "1bed88e40401b2cb7a1f76d4bab499e352fa4d0c5f31c0dbae64e24d34d7513b", ("LICENSE_1_0.txt",)),
}
BOOST_LIBRARIES = "chrono,filesystem,serialization,thread"
NEEDS = {"uhd": ("libusb", "boost"), "extio": ("libusb", "fftw")}   # the rest: libusb
# The dependencies' archives, whose symbols a bundled library keeps to itself. Not ALL: the RX-888's own driver is a
# static library inside its shared one, and the extension links against it
HIDDEN = ("libusb-1.0.a", "libfftw3f.a", "libboost_chrono.a", "libboost_filesystem.a", "libboost_thread.a",
          "libboost_atomic.a", "libboost_system.a", "libboost_serialization.a")
# Smaller libraries, per driver. libuhd exports 2000 C++ symbols the extension never uses: hiding all but its C API
# (uhd_*) lets the linker drop what only they reached, and LTO takes more. A fifth smaller, and a B210 streams the same
# (measured to 32 MS/s). driver: (compile flags, link flags, version script)
TRIM = {"uhd": ("-flto=auto", "-flto=auto", "{ global: uhd_*; local: *; };\n")}
# What a bundled library may still ask of the host: glibc and the C++ runtime
ALLOWED = ("libc.so", "libm.so", "libdl.so", "librt.so", "libpthread.so", "libstdc++.so", "libgcc_s.so", "ld-linux")


def run(*cmd, **kw):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run([str(c) for c in cmd], check=True, **kw)


def source(name: str, work: Path) -> Path:
    """The unpacked, hash-checked source of a dependency"""
    url, sha256, _ = SOURCES[name]
    archive = work / url.rsplit("/", 1)[1]
    if not archive.is_file():
        print(f"downloading {url}", flush=True)
        part = archive.with_name(archive.name + ".part")
        urllib.request.urlretrieve(url, part)
        part.rename(archive)
    with open(archive, "rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    if digest != sha256:
        sys.exit(f"error: {archive} has sha256 {digest}, not {sha256}")
    folder = work / archive.name.split(".tar")[0]
    if not folder.is_dir():
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            with tarfile.open(archive) as tar:
                tar.extractall(tmp, filter="data")
            (Path(tmp) / folder.name).rename(folder)
    return folder


# The RX-888 driver does only power-of-two transforms: real to complex forward, and complex either way. FFTW's static
# archive links what its codelet lists (codlist.c) register, so leaving the rest out of the lists leaves it out of the
# library: about 40% smaller, the same speed and (to float rounding) the same results
FFTW_RECIPE = "pow2-1"
_CODELET = re.compile(r"(?:SOLVTAB\(X\(|XSIMD\()codelet_[a-z0-9]+_(\d+)")

def prune_fftw(src: Path) -> int:
    """Leave out of FFTW's codelet lists the sizes that aren't powers of two, and the inverse real and real-to-real
    transforms. Returns how many were left out"""
    removed = 0
    for path in src.rglob("codlist.c"):
        unused = path.relative_to(src).as_posix().startswith(("rdft/scalar/r2cb/", "rdft/scalar/r2r/"))
        kept = []
        for line in path.read_text().splitlines():
            found = _CODELET.search(line)
            if found and (unused or int(found[1]) & (int(found[1]) - 1)):
                removed += 1
                continue
            kept.append(line)
        path.write_text("\n".join(kept) + "\n")
    return removed


def build_dependency(name: str, work: Path, prefix: Path, jobs: int):
    done = prefix / f".{name}"
    recipe = {"fftw": FFTW_RECIPE, "boost": BOOST_LIBRARIES}.get(name)
    stamp = SOURCES[name][1] + (f" {recipe}" if recipe else "")
    if done.is_file() and done.read_text() == stamp:
        return
    src = source(name, work)
    if name == "boost":
        run("./bootstrap.sh", f"--prefix={prefix}", f"--with-libraries={BOOST_LIBRARIES}", cwd=src)
        run("./b2", f"-j{jobs}", "link=static", "variant=release", "threading=multi", "cxxflags=-fPIC", "cflags=-fPIC",
            "-d0", "install", cwd=src)
    else:
        flags = ["--disable-shared", "--enable-static", "--with-pic", f"--prefix={prefix}", f"--libdir={prefix / 'lib'}"]
        if name == "libusb":
            flags.append("--disable-udev")
        else:
            simd = {"x86_64": ["--enable-sse2", "--enable-avx", "--enable-avx2"], "aarch64": ["--enable-neon"]}
            flags += ["--enable-float", "--disable-fortran", "--disable-doc", *simd.get(platform.machine(), [])]
        with tempfile.TemporaryDirectory(dir=work) as build, tempfile.TemporaryDirectory(dir=work) as edited:
            if name == "fftw":   # (a copy: the unpacked source stays as downloaded)
                src = Path(shutil.copytree(src, Path(edited) / src.name))
                if not prune_fftw(src):
                    sys.exit("error: FFTW's codelet lists are not as expected: update prune_fftw")
            run(src / "configure", *flags, cwd=build)
            run("make", f"-j{jobs}", cwd=build)
            run("make", "install", cwd=build)
    done.write_text(stamp)


def needed(library: Path) -> list:
    out = subprocess.run(["readelf", "-d", str(library)], check=True, capture_output=True, text=True).stdout
    return [line.split("[", 1)[1].rstrip("]") for line in out.splitlines() if "(NEEDED)" in line]


def place(lib, files) -> Path:
    """Make `files`, and the stamp of the sources they were built from, the bundled copy of `lib`"""
    target = OUT / lib.name
    shutil.rmtree(target, ignore_errors=True)
    lib._install(files, target)
    return target


def dependencies_of(drivers) -> list:
    """What `drivers`' libraries have linked into them on Linux"""
    return list(dict.fromkeys(n for d in drivers for n in NEEDS.get(d, ("libusb",))))


def bundle(driver: str, lib, work: Path, prefix: Path):
    """Build `lib` against the static dependencies and put it, its stamp and the licences in OUT"""
    cflags, ldflags, exports = TRIM.get(driver, ("", "", ""))
    if exports:
        script = work / f"{driver}.map"
        script.write_text(exports)
        ldflags += f" -Wl,--version-script={script}"
    cflags = f"-I{prefix / 'include'} -ffunction-sections -fdata-sections {cflags}".strip()
    env = {"PYSDRLIB_CACHE": str(work / "vendor"),
           "PKG_CONFIG_LIBDIR": str(prefix / "lib" / "pkgconfig"), "PKG_CONFIG_PATH": "",   # ours only, not the host's
           "CMAKE_PREFIX_PATH": str(prefix), "Boost_ROOT": str(prefix),
           "CFLAGS": cflags, "CXXFLAGS": cflags,
           "LDFLAGS": f"-L{prefix / 'lib'} -Wl,--exclude-libs,{':'.join(HIDDEN)} -Wl,--gc-sections -pthread {ldflags}".rstrip()}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        built = lib.build()
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    extra = [n for n in needed(built) if not n.startswith(ALLOWED)]
    if extra:
        sys.exit(f"error: {built} still needs {', '.join(extra)} from the host")
    target = place(lib, [built])
    run("strip", "--strip-unneeded", target / built.name)


def licences(drivers, work: Path, dependencies=True):
    """Each licence of what the bundled libraries hold, under OUT/licenses/"""
    target = OUT / "licenses"
    for driver in drivers:
        vendor = ROOT / "src" / "pysdrlib" / driver / "vendor"
        for path in vendor.rglob("*"):
            if path.is_file() and path.name.upper().startswith(("COPYING", "LICENSE", "AUTHORS")):
                to = target / driver / path.relative_to(vendor)
                to.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, to)
    for name in dependencies_of(drivers) if dependencies else ():
        (target / name).mkdir(parents=True, exist_ok=True)
        folder = source(name, work)
        for file in SOURCES[name][2]:
            shutil.copy2(folder / file, target / name / file)
        changed = "built with codelets left out of its codlist.c files (pysdrlib's tools/bundle.py, prune_fftw)\n"
        (target / name / "SOURCE").write_text(f"{SOURCES[name][0]}\nsha256 {SOURCES[name][1]}\n" + (changed if name == "fftw" else ""))


# ------------------------------------------------------------------ Windows
TRIPLET = "x64-windows-static-md"
WINDOWS = {   # driver: the vcpkg packages its library needs (those left out aren't built on Windows)
    "hackrf": ("libusb",),
    "rtl_sdr": ("libusb",),
    "bladerf": ("libusb", "pthreads"),
    "uhd": ("libusb", *(f"boost-{n}" for n in (
        "algorithm", "asio", "assign", "bind", "chrono", "circular-buffer", "container", "crc", "date-time", "dll",
        "dynamic-bitset", "endian", "filesystem", "format", "function", "graph", "heap", "icl", "interprocess",
        "lexical-cast", "lockfree", "math", "numeric-conversion", "optional", "property-tree", "serialization", "signals2", "smart-ptr",
        "thread", "tokenizer", "units", "uuid", "variant"))),
}


def release_only(work: Path) -> Path:
    """Overlay triplets that leave out vcpkg's debug builds, which nothing here uses and which double its time"""
    folder = work / "triplets"
    folder.mkdir(parents=True, exist_ok=True)
    for name, crt, library in ((TRIPLET, "dynamic", "static"), ("x64-windows", "dynamic", "dynamic")):
        (folder / f"{name}.cmake").write_text(
            f"set(VCPKG_TARGET_ARCHITECTURE x64)\nset(VCPKG_CRT_LINKAGE {crt})\n"
            f"set(VCPKG_LIBRARY_LINKAGE {library})\nset(VCPKG_BUILD_TYPE release)\n")
    return folder


def vcpkg_root() -> Path:
    for name in ("VCPKG_ROOT", "VCPKG_INSTALLATION_ROOT"):
        if os.environ.get(name) and (Path(os.environ[name]) / "vcpkg.exe").is_file():
            return Path(os.environ[name]).resolve()
    sys.exit("error: set VCPKG_ROOT to a bootstrapped vcpkg (https://github.com/microsoft/vcpkg)")


def windows_args(driver: str, vcpkg: Path, installed: Path, work: Path) -> list:
    """CMake's configure arguments for a driver's library: where vcpkg put what each project looks for in its own way"""
    root = installed / TRIPLET
    include, libusb = root / "include" / "libusb-1.0", (root / "lib" / "libusb-1.0.lib").as_posix()
    args = [f"-DCMAKE_TOOLCHAIN_FILE={(vcpkg / 'scripts' / 'buildsystems' / 'vcpkg.cmake').as_posix()}",
            f"-DVCPKG_TARGET_TRIPLET={TRIPLET}", f"-DVCPKG_INSTALLED_DIR={installed.as_posix()}",
            f"-DPKG_CONFIG_EXECUTABLE={(installed / 'x64-windows' / 'tools' / 'pkgconf' / 'pkgconf.exe').as_posix()}"]
    if driver == "hackrf":
        args += [f"-DLIBUSB_INCLUDE_DIR={include.as_posix()}", f"-DLIBUSB_LIBRARY={libusb}"]
    elif driver == "bladerf":   # upstream expects the folder of a pthreads-win32 release, licence and all
        pthreads, lib = work / "pthreads", (root / "lib" / "pthreadVC3.lib").as_posix()
        pthreads.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / "share" / "pthreads" / "copyright", pthreads / "COPYING.LIB")
        args += ["-DLIBUSB_SKIP_VERSION_CHECK=ON", f"-DLIBUSB_HEADER_FILE={(include / 'libusb.h').as_posix()}",
                 f"-DLIBUSB_LIBRARIES={libusb}", f"-DLIBPTHREADSWIN32_PATH={pthreads.as_posix()}",
                 f"-DLIBPTHREADSWIN32_HEADER_FILE={(root / 'include' / 'pthread.h').as_posix()}",
                 f"-DPTHREAD_LIBRARY={lib}", f"-DPTHREAD_DLL={lib}"]   # (static: there is no DLL to ship)
    return args


def windows(drivers, libs, work: Path) -> None:
    vcpkg = vcpkg_root()
    installed = work / "installed"
    tool = [vcpkg / "vcpkg.exe", "install", f"--x-install-root={installed}", f"--vcpkg-root={vcpkg}",
            f"--overlay-triplets={release_only(work)}"]
    run(*tool, "pkgconf:x64-windows", cwd=work)
    packages = dict.fromkeys(p for d in drivers for p in WINDOWS[d])
    run(*tool, *(f"{p}:{TRIPLET}" for p in packages), cwd=work)
    os.environ["PKG_CONFIG_PATH"] = str(installed / TRIPLET / "lib" / "pkgconfig")
    os.environ["PYSDRLIB_CACHE"] = str(work / "vendor")
    os.environ.setdefault("CL", "/MP")      # MSBuild gives a project's files to one compiler, which else takes them in turn
    for driver in drivers:
        lib = libs[driver]
        name = f"{lib.name}.lib"
        built = lib.build(cmake_args=windows_args(driver, vcpkg, installed, work), also=(name,))
        if not (built.parent / name).is_file():
            sys.exit(f"error: the {driver} build left no import library {name}")
        place(lib, [built, built.parent / name])
    licences(drivers, work, dependencies=False)
    for package in packages:
        to = OUT / "licenses" / package
        to.mkdir(parents=True, exist_ok=True)
        shutil.copy2(installed / TRIPLET / "share" / package / "copyright", to / "copyright")
    for path in sorted(OUT.glob("*/*.dll")):
        print(f"{path.stat().st_size / 1e6:6.2f} MB  {path.relative_to(ROOT)}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("drivers", nargs="*", help="whose libraries (default: all)")
    parser.add_argument("--work", type=Path, default=ROOT / "build" / "bundle")
    args = parser.parse_args(argv)
    if not sys.platform.startswith(("linux", "win32")):
        sys.exit("error: bundling is for Linux and Windows wheels")
    sys.path.insert(0, str(ROOT / "src"))
    from pysdrlib._ext import build, utils
    libs = build.libraries()
    if sys.platform == "win32":
        libs = {d: lib for d, lib in libs.items() if d in WINDOWS}
    drivers = args.drivers or list(libs)
    if unknown := [d for d in drivers if d not in libs]:
        sys.exit(f"error: no library for {', '.join(unknown)} (have: {', '.join(libs)})")
    work = args.work.resolve()
    if sys.platform == "win32":
        work.mkdir(parents=True, exist_ok=True)
        windows(drivers, libs, work)
        return 0
    prefix = work / "prefix"
    prefix.mkdir(parents=True, exist_ok=True)
    jobs = utils.build_jobs()
    for name in dependencies_of(drivers):
        build_dependency(name, work, prefix, jobs)
    for driver in drivers:
        bundle(driver, libs[driver], work, prefix)
    licences(drivers, work)
    for path in sorted(OUT.glob("*/lib*.so*")):
        print(f"{path.stat().st_size / 1e6:6.2f} MB  {path.relative_to(ROOT)}  needs {', '.join(needed(path))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
