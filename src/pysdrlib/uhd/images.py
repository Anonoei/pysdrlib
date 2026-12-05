"""Where UHD finds the images a B2xx loads: its USB firmware (to be found at all) and an FPGA image (when opened).

libuhd looks in `UHD_IMAGES_DIR`, then its own install prefix (`/usr/share/uhd/images`). `configure()` points
`UHD_IMAGES_DIR` at the first of these that has what is needed:

    1. UHD_IMAGES_DIR as the user set it
    2. pysdrlib's cache, filled by `pysdrlib images` (the images that match the bundled UHD)
    3. the system's UHD images (/usr/share/uhd/images, /usr/local/share/uhd/images)

See `pysdrlib.images`.
"""
import os
from pathlib import Path

from .. import images

SYSTEM_DIRS = (Path("/usr/share/uhd/images"), Path("/usr/local/share/uhd/images"))
FIRMWARE = "usrp_b200_fw.hex"
_ours = None    # what `configure` put in UHD_IMAGES_DIR: not the user's choice

def cache_dir() -> Path:
    return images.directory("uhd")

def has_images(path, model: str | None = None) -> bool:
    """`path` holds the firmware and the FPGA image of `model` (an `images.uhd_model` name; None: of any B2xx)"""
    path = Path(path)
    fpga = f"usrp_{model}_fpga.bin" if model else "usrp_b2*_fpga*.bin"
    return path.is_dir() and (path / FIRMWARE).is_file() and any(path.glob(fpga))

def _asked() -> list:
    """The directories of UHD_IMAGES_DIR as the user set it"""
    value = os.environ.get("UHD_IMAGES_DIR", "")
    return [] if value == _ours else [Path(p) for p in value.split(os.pathsep) if p]

def find(model: str | None = None):
    """Directory holding a B2xx's images, or None"""
    candidates = [*_asked(), cache_dir(), *SYSTEM_DIRS]
    return next((p for p in candidates if has_images(p, model)), None)

def configure(model: str | None = None):
    """Make sure libuhd will find the images (does not download). Returns the directory, or None"""
    global _ours
    asked = bool(_asked())
    found = find(model)
    if found is not None and str(found) != os.environ.get("UHD_IMAGES_DIR"):
        if not asked or found in _asked():
            os.environ["UHD_IMAGES_DIR"] = _ours = str(found)
        else:   # the user's directory lacks them: leave it, UHD says what it misses
            return None
    return found

def firmware_missing() -> bool:
    """No directory UHD would look in has the B2xx firmware: UHD can't even find such a radio"""
    return not any((p / FIRMWARE).is_file() for p in [*_asked(), cache_dir(), *SYSTEM_DIRS])

def point_at_firmware():
    """With the firmware but no FPGA image yet in the cache: let discovery find the firmware there"""
    global _ours
    if find() is None and not _asked() and (cache_dir() / FIRMWARE).is_file():
        os.environ["UHD_IMAGES_DIR"] = _ours = str(cache_dir())

def prepare(lib, args: str):
    """Before opening a B2xx: with PYSDRLIB_IMAGES=auto, fetch what it lacks. lib: the extension (to learn the model)"""
    model = None
    if images.auto():
        if firmware_missing():
            images.fetch("fw")
        point_at_firmware()
        wanted = dict(p.split("=", 1) for p in args.split(",") if "=" in p)
        for d in lib.uhd.find("type=b200"):
            if wanted.get("serial") in (None, d.get("serial")):
                model = images.uhd_model(d.get("product") or "")
                break
        if model and find(model) is None:
            images.fetch("fw")   # (a directory is used whole: the firmware goes beside the FPGA image)
            images.fetch(model)
    return configure(model)

HELP = ("The B2xx images were not found. `pysdrlib images` fetches them (or set PYSDRLIB_IMAGES=auto; "
        "`pysdrlib images --from DIR` offline; UHD_IMAGES_DIR for your own).")
