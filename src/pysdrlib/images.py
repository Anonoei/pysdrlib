"""FPGA and firmware images some radios load from the host: fetched, or installed from files you have

    pysdrlib images                       # fetch what the radios attached here need
    pysdrlib images uhd                   # every B2xx image (a model: b200, b210, b200mini, b205mini)
    pysdrlib images bladerf               # the bladeRF 2.0 micro's (xA4, xA5, xA9)
    pysdrlib images --all
    pysdrlib images --from DIR_OR_FILE    # install files you copied here: an offline machine
    pysdrlib images --list                # what there is, and where it was found

A USRP B2xx loads USB firmware (before it can even be found) and an FPGA image (at open). A bladeRF loads an FPGA image
from the host only when its flash holds none. Other radios need nothing here.

Downloads are the vendors' own, over HTTPS, of the versions that match the vendor libraries pysdrlib carries, each
checked against a pinned SHA-256. They go to the per-user cache (`PYSDRLIB_CACHE` moves it). Nothing is downloaded unless
you ask: `pysdrlib images`, or `PYSDRLIB_IMAGES=auto` in the environment, which lets opening a radio fetch what it lacks.

Where a radio's images are looked for: `UHD_IMAGES_DIR` / `BLADERF_SEARCH_DIR` if you set them, then pysdrlib's cache,
then where the system's packages put them.

To use images of your own (a third-party board's, a custom FPGA build), set that variable to their directory.
"""
import hashlib
import io
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import logger
from ._ext import utils
from .status import Status, short

__all__ = ["directory", "have", "fetch", "install", "auto"]

UHD_VERSION = "4.9.0.0"            # the vendored UHD these are the images of (its images/manifest.txt)
BLADERF_FPGA = "v0.15.3"           # the newest FPGA the vendored libbladeRF (2024.05) knows
_ETTUS = "https://files.ettus.com/binaries/cache/b2xx"
_NUAND = f"https://www.nuand.com/fpga/{BLADERF_FPGA}"

_log = logger.new("images")

@dataclass(frozen=True)
class _Image:
    """One download: the family it belongs to, its URL and hash, and the files it holds"""
    family: str          # "uhd" or "bladerf"
    url: str
    sha256: str
    files: tuple

_IMAGES = {
    "fw": _Image("uhd", f"{_ETTUS}/uhd-7f7d016/b2xx_common_fw_default-g7f7d016.zip",
                 "22ac0e54cc90d53d8494d481439447a0c89b9bbaced6fabe24df260eda3ce3a3", ('usrp_b200_fw.hex', 'usrp_b200_bl.img')),
    "b200": _Image("uhd", f"{_ETTUS}/uhd-c37b318/b2xx_b200_fpga_default-gc37b318.zip",
                 "35542b8a2b6a6dfd3aa155c35364af85c2599cfb692b0cf94013c5342c945448", ('usrp_b200_fpga.bin',)),
    "b210": _Image("uhd", f"{_ETTUS}/uhd-c37b318/b2xx_b210_fpga_default-gc37b318.zip",
                 "ab1cdbe93090fdcf590a79cbe938749f8a5fbd7b45422b7833b8c841aa2106b4", ('usrp_b210_fpga.bin',)),
    "b200mini": _Image("uhd", f"{_ETTUS}/uhd-c37b318/b2xx_b200mini_fpga_default-gc37b318.zip",
                 "c1865c6e574cf453a688c6bfb8fe5e3646cd53458ae403cf11d3eeb7dc6a9918", ('usrp_b200mini_fpga.bin',)),
    "b205mini": _Image("uhd", f"{_ETTUS}/uhd-c37b318/b2xx_b205mini_fpga_default-gc37b318.zip",
                 "dce96120e3512d6e21bb061811c4021cbc90ac4d787248ad821337b7389ff3c4", ('usrp_b205mini_fpga.bin',)),
    "xA4": _Image("bladerf", f"{_NUAND}/hostedxA4.rbf",
                 "eaa415650b6b00e75f1e28c2a860d8f90577b1f4648b2f7b88a65745f464a6db", ("hostedxA4.rbf",)),
    "xA5": _Image("bladerf", f"{_NUAND}/hostedxA5.rbf",
                 "d02d07778dfec9b02447aec174c830a5d178448807bdd56830e7da7fceacf5aa", ("hostedxA5.rbf",)),
    "xA9": _Image("bladerf", f"{_NUAND}/hostedxA9.rbf",
                 "3222349aea26a304a0ecd31858cb3ae032f39ec49b81b2ee9c8a4c9ea1b8f4e7", ("hostedxA9.rbf",)),
}

def directory(family: str) -> Path:
    """The cache a family's images go to"""
    return utils.user_cache("uhd" if family == "uhd" else "bladeRF") / "images"

def have(name: str) -> bool:
    """The files of image `name` are all in the cache"""
    image = _IMAGES[name]
    return all((directory(image.family) / f).is_file() for f in image.files)

def auto() -> bool:
    """PYSDRLIB_IMAGES=auto: opening a radio may fetch the images it lacks"""
    return os.environ.get("PYSDRLIB_IMAGES", "").lower() == "auto"

def _download(url: str, show=None) -> bytes:
    import urllib.request   # (here: finding radios loads this module, and needs none of it)
    request = urllib.request.Request(url, headers={"User-Agent": "pysdrlib"})
    data = io.BytesIO()
    with urllib.request.urlopen(request, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0)
        name = url.rsplit("/", 1)[1]
        with Status(lambda: f"{name}  {short(data.tell(), 'B')}" + (f"  {data.tell() / total:4.0%}" if total else ""),
                    show) as status:
            while block := response.read(1 << 16):
                data.write(block)
                status.update()
    return data.getvalue()

def _put(target: Path, content: bytes):
    """Write a file whole or not at all (another program may be reading, or fetching the same)"""
    target.parent.mkdir(parents=True, exist_ok=True)
    utils._replace(target, lambda temp: temp.write_bytes(content))

def fetch(name: str, force: bool = False, show=None) -> Path:
    """Download image `name` ("fw", "b210", "xA4"...: `pysdrlib images --list`) into the cache, unless it is there. Returns the directory. Raises
    RuntimeError when it can't be had or isn't what was pinned"""
    import zipfile   # (here: finding radios loads this module, and needs none of it)
    image = _IMAGES[name]
    target = directory(image.family)
    if have(name) and not force:
        return target
    _log.warning("downloading %s", image.url)
    try:
        data = _download(image.url, show)
    except OSError as exc:
        raise RuntimeError(f"could not download {image.url}: {exc}. Download it elsewhere and use "
                           f"`pysdrlib images --from FILE`") from exc
    digest = hashlib.sha256(data).hexdigest()
    if digest != image.sha256:
        raise RuntimeError(f"{image.url} is not the file expected: its SHA-256 is {digest}, not {image.sha256}")
    if image.url.endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for file in image.files:   # only the names expected: nothing an archive says goes anywhere else
                _put(target / file, archive.read(file))
    else:
        _put(target / image.files[0], data)
    return target

_FILES = {file: image.family for image in _IMAGES.values() for file in image.files}

def install(source) -> list:
    """Copy images you have into the cache: a file, a vendor's zip, or a directory of them, known by their names. They
    are yours, so no hash is checked. Returns what was installed; raises RuntimeError when nothing there is known"""
    import zipfile   # (here: finding radios loads this module, and needs none of it)
    source = Path(source)
    if not source.exists():
        raise RuntimeError(f"no such file or directory: {source}")
    found = []
    for path in sorted(source.iterdir()) if source.is_dir() else [source]:
        if path.name in _FILES and path.is_file():
            _put(directory(_FILES[path.name]) / path.name, path.read_bytes())
            found.append(path.name)
        elif path.suffix == ".zip" and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for member in archive.namelist():
                    name = member.rsplit("/", 1)[-1]
                    if name in _FILES:
                        _put(directory(_FILES[name]) / name, archive.read(member))
                        found.append(name)
    if not found:
        raise RuntimeError(f"{source} holds no image pysdrlib knows ({', '.join(sorted(_FILES))})")
    return found

_USB = Path("/sys/bus/usb/devices")

def usb_attached(vendor: str, product: str | None = None, root=_USB) -> bool:
    """A USB device with this vendor (and product) id is attached (Linux; False where that can't be told)"""
    for device in root.glob("*"):
        try:
            if (device / "idVendor").read_text().strip() == vendor and \
                    (product is None or (device / "idProduct").read_text().strip() == product):
                return True
        except OSError:
            pass
    return False

def uhd_model(product: str) -> str | None:
    """The image name for a B2xx UHD calls `product` ("B210", "B205mini"...)"""
    model = product.lower()
    model = {"b206mini": "b205mini"}.get(model, model)
    return model if model in _IMAGES else None

def _group(name: str) -> list:
    if name in _IMAGES:
        return [name]
    found = [key for key, image in _IMAGES.items() if image.family == name]
    if not found:
        raise RuntimeError(f"no images {name!r} (have: uhd, bladerf, {', '.join(_IMAGES)})")
    return found

def _attached(show) -> list:
    """Fetch what the radios attached here need; returns the names fetched or already there"""
    from . import devices
    done = []
    if usb_attached("2500"):                                # an Ettus USB radio: its firmware first, to learn which
        fetch("fw", show=show)
        done.append("fw")
        from .uhd import images as uhd_images
        uhd_images.configure()
        models = [uhd_model(info.extra.get("product", "")) for info in devices.find("uhd")]
        if not any(models):
            print("could not tell which B2xx is attached (see `pysdrlib build`, and permissions): "
                  "`pysdrlib images uhd` fetches them all", file=sys.stderr)
        for model in dict.fromkeys(m for m in models if m):
            fetch(model, show=show)
            done.append(model)
    if usb_attached("2cf0", "5250"):                        # a bladeRF 2.0 micro: its size isn't known until open
        for name in _group("bladerf"):
            fetch(name, show=show)
            done.append(name)
    return done

def add_arguments(sub):
    """Add the `images` command to the `pysdrlib` command's subparsers"""
    p = sub.add_parser("images", help="fetch the FPGA and firmware images radios need",
                       description=__doc__.split("\n\n")[0])
    p.add_argument("names", nargs="*", metavar="NAME", help="uhd, bladerf, or a model (none: what the attached radios need)")
    p.add_argument("--all", action="store_true", help="every image")
    p.add_argument("--from", dest="source", metavar="PATH", help="install a file, zip or directory you have")
    p.add_argument("--list", action="store_true", help="show which images are in the cache")
    p.add_argument("--force", action="store_true", help="download even what is already there")

def run(args) -> int:
    """`pysdrlib images`: returns the exit status"""
    try:
        if args.source:
            for name in install(args.source):
                print(f"installed {name}")
        elif args.list:
            for name, image in _IMAGES.items():
                where = directory(image.family) if have(name) else "missing"
                print(f"{image.family:<8} {name:<9} {where}")
        elif args.all or args.names:
            names = list(_IMAGES) if args.all else [n for name in args.names for n in _group(name)]
            for name in dict.fromkeys(names):
                print(f"{name}: {fetch(name, force=args.force)}")
        elif not _USB.is_dir():
            print("error: which radios are attached can only be told on Linux: name what to fetch (`pysdrlib images uhd` "
                  "or `bladerf`)", file=sys.stderr)
            return 1
        else:
            done = _attached(None)
            print(f"ready: {', '.join(done)}" if done else
                  "no radio attached here needs an image (`pysdrlib images --all` fetches every one)")
    except (RuntimeError, OSError, ImportError) as exc:   # (ImportError: libuhd isn't there to ask)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0
