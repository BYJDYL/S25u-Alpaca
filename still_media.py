"""Read and archive the one Pro Photo DNG created after a handset snapshot."""

import hashlib
import math
import os
import re
import shlex
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from . import adb


DEFAULT_REMOTE_DIR = "/sdcard/DCIM/Camera"

_METADATA_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.5
_STABLE_FOR_S = 2.0
_WRITE_ALLOWANCE_S = 30.0
_PULL_TIMEOUT_S = 120.0
_VERIFICATION_ALLOWANCE_S = 150.0


@dataclass(frozen=True)
class PulledDng:
    path: Path
    remote_path: str
    size: int
    sha256: str


def _valid_remote_part(part: str) -> bool:
    return (
        bool(part) and part.isprintable() and part not in (".", "..")
        and "\\" not in part and "\ufffd" not in part
    )


def _validate_source(serial: str, remote_dir: str) -> None:
    if not isinstance(serial, str) or not serial.strip():
        raise ValueError("An explicit ADB serial is required to collect handset DNGs")
    parts = remote_dir.split("/") if isinstance(remote_dir, str) else []
    if (
        parts[:3] != ["", "sdcard", "DCIM"]
        or len(parts) < 4
        or any(not _valid_remote_part(part) for part in parts[3:])
    ):
        raise ValueError("Choose a canonical camera directory below /sdcard/DCIM")


def _snapshot(serial: str, remote_dir: str, timeout: float) -> set[str]:
    command = (
        f"toybox find {shlex.quote(remote_dir)} -mindepth 1 -maxdepth 2 "
        r"\( -type d ! -iname RAW -prune \) -o \( -type f -iname '*.dng' -print0 \)"
    )
    output = adb.run_adb("shell", "-T", command, serial=serial, timeout=timeout)
    if output and not output.endswith("\0"):
        raise RuntimeError("Received an incomplete DNG listing from the handset")

    prefix = remote_dir + "/"
    paths = set()
    for path in output.split("\0")[:-1]:
        parts = path.removeprefix(prefix).split("/")
        if not path.startswith(prefix) or any(not _valid_remote_part(part) for part in parts):
            raise RuntimeError(f"Received an unsafe DNG path from the handset ({path!r})")
        if len(parts) != 1 and (len(parts) != 2 or parts[0].casefold() != "raw"):
            continue
        if parts[-1].casefold().endswith(".dng"):
            paths.add(path)
    return paths


def dng_snapshot(serial: str, remote_dir: str = DEFAULT_REMOTE_DIR) -> set[str]:
    """List absolute handset DNG paths in the camera directory and its immediate RAW folder."""
    _validate_source(serial, remote_dir)
    return _snapshot(serial, remote_dir, _METADATA_TIMEOUT_S)


def _time_left(deadline: float, action: str) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"Timed out {action}")
    return remaining


def _only_new_dng(
    before: set[str], serial: str, remote_dir: str, timeout: float,
) -> str | None:
    new_paths = _snapshot(serial, remote_dir, timeout) - before
    if len(new_paths) > 1:
        raise RuntimeError(f"Expected one new handset DNG but found {len(new_paths)} ({sorted(new_paths)!r})")
    return next(iter(new_paths), None)


def _remote_stat(path: str, serial: str, timeout: float) -> tuple[int, int, str]:
    # Use the modification timestamp with subsecond precision where available.
    command = f"toybox stat -c '%s %i %y' {shlex.quote(path)}"
    output = adb.run_adb("shell", "-T", command, serial=serial, timeout=timeout)
    try:
        size, inode, modified = output.split(maxsplit=2)
        result = int(size), int(inode), modified
    except ValueError as exc:
        raise RuntimeError(f"Received invalid DNG file metadata for {path!r}") from exc
    if result[0] < 0 or result[1] < 0 or not modified.isprintable():
        raise RuntimeError(f"Received invalid DNG file metadata for {path!r}")
    return result


def _remote_sha256(path: str, serial: str, timeout: float) -> str:
    command = f"toybox sha256sum < {shlex.quote(path)}"
    output = adb.run_adb("shell", "-T", command, serial=serial, timeout=timeout)
    match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+-", output)
    if match is None:
        raise RuntimeError(f"Received an invalid SHA-256 checksum for {path!r}")
    return match[1].lower()


def _wait_for_stable_dng(
    before: set[str], serial: str, remote_dir: str, exposure_s: float,
) -> tuple[str, tuple[int, int, str]]:
    exposure_end = time.monotonic() + exposure_s
    deadline = exposure_end + _WRITE_ALLOWANCE_S
    action = f"waiting for a new DNG under {remote_dir}"
    candidate = None
    last_stat = None
    stable_since = 0.0
    while True:
        timeout = min(_METADATA_TIMEOUT_S, _time_left(deadline, action))
        path = _only_new_dng(before, serial, remote_dir, timeout)
        if candidate is not None and path != candidate:
            raise RuntimeError(f"New handset DNG changed or disappeared while waiting ({candidate!r})")
        candidate = path
        if candidate is not None and time.monotonic() >= exposure_end:
            action = f"waiting for DNG {candidate!r} to finish writing"
            timeout = min(_METADATA_TIMEOUT_S, _time_left(deadline, action))
            observed = _remote_stat(candidate, serial, timeout)
            now = time.monotonic()
            if observed != last_stat or observed[0] == 0:
                last_stat, stable_since = observed, now
            elif now - stable_since >= _STABLE_FOR_S:
                _time_left(deadline, action)
                return candidate, observed
        time.sleep(min(_POLL_INTERVAL_S, _time_left(deadline, action)))


def collect_one_dng(
    before: set[str], *,
    serial: str,
    archive_dir: Path,
    exposure_s: float,
    remote_dir: str = DEFAULT_REMOTE_DIR,
) -> PulledDng:
    """Archive one unchanged DNG using a baseline from the same serial and directory.

    A failed pull or verification can leave an isolated .dng-pull-*/payload.part
    under the attempt directory for inspection. Handset operations only read files.
    """
    _validate_source(serial, remote_dir)
    if not math.isfinite(exposure_s) or exposure_s <= 0:
        raise ValueError("DNG exposure must be positive and finite")
    baseline = set(before)
    remote_path, stable_stat = _wait_for_stable_dng(baseline, serial, remote_dir, exposure_s)

    leaf = remote_path.rsplit("/", 1)[-1]
    if (
        any(char in '<>:"|?*' for char in leaf)
        or PureWindowsPath(leaf).is_reserved()
        or len(leaf.encode("utf-16-le")) > 510
    ):
        raise ValueError(f"DNG filename is unsafe for the Windows archive ({leaf!r})")

    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    destination = archive_dir / leaf
    if os.path.lexists(destination):
        raise FileExistsError(f"DNG archive already exists at {destination}")

    deadline = time.monotonic() + _VERIFICATION_ALLOWANCE_S
    action = f"archiving DNG {remote_path!r}"

    def metadata_timeout() -> float:
        return min(_METADATA_TIMEOUT_S, _time_left(deadline, action))

    def check_unique_candidate() -> None:
        if _only_new_dng(baseline, serial, remote_dir, metadata_timeout()) != remote_path:
            raise RuntimeError(f"New handset DNG changed or disappeared while archiving ({remote_path!r})")

    def check_stat() -> None:
        if _remote_stat(remote_path, serial, metadata_timeout()) != stable_stat:
            raise RuntimeError(f"Handset DNG metadata changed while archiving ({remote_path!r})")

    digest = _remote_sha256(remote_path, serial, metadata_timeout())
    check_unique_candidate()
    check_stat()

    pending_dir = Path(tempfile.mkdtemp(prefix=".dng-pull-", dir=archive_dir))
    pending = pending_dir / "payload.part"
    try:
        adb.run_adb(
            "pull", remote_path, str(pending),
            serial=serial, timeout=min(_PULL_TIMEOUT_S, _time_left(deadline, action)),
        )
        check_unique_candidate()
        check_stat()
        if _remote_sha256(remote_path, serial, metadata_timeout()) != digest:
            raise RuntimeError(f"Handset DNG SHA-256 changed while archiving ({remote_path!r})")
        if not pending.is_file():
            raise RuntimeError(f"ADB did not create the temporary DNG at {pending}")
        size = pending.stat().st_size
        if size != stable_stat[0]:
            raise RuntimeError(f"Pulled DNG is {size} bytes but the handset reported {stable_stat[0]}")
        with pending.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise RuntimeError("Pulled DNG SHA-256 does not match the handset")
        check_stat()
        check_unique_candidate()
        _time_left(deadline, action)

        try:
            if os.name == "nt":
                pending.rename(destination)  # Windows rename fails if the destination exists.
            else:
                destination.hardlink_to(pending)
                with suppress(OSError):
                    pending.unlink()
        except FileExistsError as exc:
            raise FileExistsError(
                f"DNG archive already exists at {destination}. Verified bytes are at {pending}"
            ) from exc
    except (OSError, RuntimeError) as exc:
        exc.add_note(f"Temporary DNG bytes, if written, are at {pending}")
        raise
    finally:
        with suppress(OSError):
            pending_dir.rmdir()

    return PulledDng(destination, remote_path, size, digest)
