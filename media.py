from . import adb
import time
import shlex
from pathlib import Path
from tempfile import TemporaryDirectory
import numpy as np
import tifffile # type: ignore


def list_dngs() -> set[str]:
    command = (
        "toybox find /sdcard/DCIM/Camera -mindepth 1 -maxdepth 2 "
        r"\( -type d ! -iname RAW -prune \) -o "
        r"\( -type f -iname '*.dng' -print0 \)"
    )
    output = adb.run_adb("shell", "-T", command)
    if output and not output.endswith("\0"):
        raise RuntimeError("Incomplete DNG listing from the phone")
    return set (output.split("\0")[:-1])

def wait_for_new_dng(before: set[str], timeout: float = 30.0) -> str:
    deadline = time.monotonic() + timeout
    path = None
    last_state = None
    stable_since = 0.0

    while time.monotonic() < deadline:
        new_paths = list_dngs() - before
        if len(new_paths) > 1:
            raise RuntimeError(f"Expected one new DNG, found {len(new_paths)}")

        current = next(iter(new_paths), None)
        if path is not None and current != path:
            raise RuntimeError("The new DNG changed or disappeared")
        path = current

        if path is not None:
            state = adb.run_adb("shell", "-T", f"toybox stat -c '%s %i %y' {shlex.quote(path)}")
            size = int(state.split(maxsplit=1)[0])
            now = time.monotonic()
            if size <= 0 or state != last_state:
                last_state = state
                stable_since = now
            elif now - stable_since >= 2.0:
                return path
            
        time.sleep(0.5)

    raise TimeoutError("No new DNG appeared in Camera or Camera/RAW")

def pull_dng(remote_path: str) -> Path:
    name = remote_path.rsplit("/", 1)[-1]
    if not name.lower().endswith(".dng") or ":" in name or Path(name).name != name:
        raise ValueError(f"Invalid DNG filename: {name!r}")

    archive = adb.DATA_ROOT / "captures" / "pro-photo"
    archive.mkdir(parents=True, exist_ok=True)
    destination = archive / name
    if destination.exists():
        raise FileExistsError(f"DNG already exists: {destination}")

    expected_size = int(adb.run_adb("shell", "-T", f"toybox stat -c '%s' {shlex.quote(remote_path)}"))
    with TemporaryDirectory(prefix=".dng-pull-", dir=archive) as folder:
        staged = Path(folder) / name
        adb.run_adb("pull", remote_path, str(staged), timeout=30)
        if expected_size <= 0 or staged.stat().st_size != expected_size:
            raise RuntimeError(f"Transfer size mismatch for {remote_path}")
        staged.rename(destination)

    return destination

def read_dng_green(path: str | Path) -> np.ndarray:
    with tifffile.TiffFile(path) as dng:
        page = dng.pages[0]
        if not (
            dng.is_dng
            and page.photometric == tifffile.PHOTOMETRIC.LINEAR_RAW
            and page.axes == "YXS"
            and page.samplesperpixel == 3
            and page.bitspersample == 12
            and page.dtype == np.uint16
        ):
            raise ValueError("Expected a 12-bit RGB LinearRaw DNG")

        size = dng.filehandle.size
        segments = zip(page.dataoffsets, page.databytecounts, strict=True)
        if not page.dataoffsets or any(offset <= 0 or count <= 0 or count > size - offset for offset, count in segments):
            raise ValueError("Incomplete DNG image data")

        green = page.asarray()[..., 1]
        if green.max() > 4095:
            raise ValueError("DNG samples exceed 12 bits")
        return green * 16
