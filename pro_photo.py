"""Inspect or take one supervised still in manually configured Samsung Pro Photo."""

import argparse
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import tifffile

from . import adb
from .dng import write_green_tiff


CAMERA_PACKAGE = "com.sec.android.app.camera"
DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CAMERA_ID = re.compile(r"com\.sec\.android\.app\.camera:id/([A-Za-z][A-Za-z0-9_]{0,95})")
_SHUTTER_ID = re.compile(
    r"(?:(?:floating|main|photo|still)_)?(?:shutter(?:_button|_control)?|"
    r"center_button|capture_button|take_(?:photo|picture)_button)(?:_container|_view)?"
)
_MODE_ID = re.compile(
    r"(?:(?:current|camera|shooting|capture)_)?mode"
    r"(?:_(?:name|text|label|indicator|title|button|item(?:_text|_container|_button(?:_full)?)?))?"
)
_STOP_ID = re.compile(
    r"(?:^|_)(?:record(?:ing)?|stop|pause|resume|countdown|"
    r"capture_progress|capture_in_progress|(?:start|take|capture)_video|"
    r"video_(?:start|shutter|capture|snapshot))(?:_|$)"
)
_PHOTO_DESC = re.compile(
    r"(?:take|capture) (?:a )?(?:photo|picture|photograph|still image|still photo)(?: button)?"
)
_STOP_DESC = re.compile(
    r"\b(?:record(?:ing)?|(?:stop|pause|resume|cancel) (?:capture|timer)|"
    r"(?:start|stop|pause|resume|cancel) (?:a )?video|"
    r"(?:take|capture) (?:a )?video|video (?:shutter|capture))\b"
)
_STOP_LABELS = {
    "start recording", "stop recording", "pause recording", "resume recording",
    "record video", "start video", "start video recording", "stop video recording", "stop",
}
_SHUTTER_LABELS = {"shutter", "shutter button", "capture", "capture button"}
_DIAGNOSTIC_LABELS = _STOP_LABELS | _SHUTTER_LABELS
_TOUCH_FLAGS = ("clickable", "long-clickable", "scrollable", "checkable")
_TUTORIAL_DISMISS = re.compile(
    r"\b(?:(?:tap|touch)(?: anywhere| outside| here| the screen)? to dismiss|dismiss (?:tutorial|guide))\b"
)
_MODE_NAMES = {
    "pro", "pro photo", "photo", "video", "pro video", "portrait", "portrait video",
    "night", "food", "panorama", "slow motion", "super slow-mo", "hyperlapse",
    "director's view", "dual rec", "single take", "more", "fun", "expert raw",
}
_BOUNDS = re.compile(r"\[(-?[0-9]{1,5}),(-?[0-9]{1,5})\]\[(-?[0-9]{1,5}),(-?[0-9]{1,5})\]")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
_RESERVED_NAME = re.compile(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", re.IGNORECASE)


class PhotoError(RuntimeError):
    """A concise, safe operator diagnostic."""


@dataclass(frozen=True)
class Shutter:
    resource_id: str
    description: str
    bounds: tuple[int, int, int, int]

    @property
    def point(self) -> tuple[int, int]:
        left, top, right, bottom = self.bounds
        return (left + right) // 2, (top + bottom) // 2

    def tap(self, serial: str) -> None:
        x, y = self.point
        adb.run_adb("shell", "input", "tap", str(x), str(y), timeout=5, serial=serial)


@dataclass(frozen=True)
class CameraCheck:
    reason: str
    shutter: Shutter | None = None
    mode: str | None = None
    controls: tuple[str, ...] = ()


def _label(value: str) -> str:
    return " ".join(value.casefold().split()).rstrip(".")


def _mode_label(value: str) -> tuple[str | None, bool]:
    value = re.sub(r", [0-9]+ of [0-9]+$", "", value)
    name = re.sub(r"^(?:selected|current mode)[:, -]+", "", value)
    explicit = name != value or name.endswith((", selected", " selected", ", current mode"))
    if name.endswith((" not selected", " unselected")):
        explicit = False
    name = re.sub(r"[:, -]+(?:not selected|unselected|selected|current mode)$", "", name)
    name = name.removesuffix(" mode")
    if name == "pro":
        name = "pro photo"
    return (name if name in _MODE_NAMES else None), explicit


def _safe_label(value: str) -> str:
    if not value:
        return "<empty>"
    mode, _ = _mode_label(value)
    if len(value) <= 48 and (
        mode or _PHOTO_DESC.fullmatch(value) or _STOP_DESC.fullmatch(value)
        or value in _DIAGNOSTIC_LABELS
    ):
        return value
    return "<redacted>"


def _visible_nodes(root, width: int, height: int):
    """Return potentially visible default-display views and their available geometry."""
    nodes = {}
    hidden = set()
    disabled = set()
    parents = {child: parent for parent in root.iter() for child in parent}
    for node in root.iter("node"):
        if (
            parents[node] in hidden or node.get("visible-to-user", "true") != "true"
            or node.get("display-id", "0") != "0"
        ):
            hidden.add(node)
            continue
        if parents[node] in disabled or node.get("enabled") == "false":
            disabled.add(node)
        enabled = node not in disabled and node.get("enabled") == "true"
        match = _BOUNDS.fullmatch(node.get("bounds", ""))
        if not match:
            nodes[node] = (None, enabled)
            continue
        left, top, right, bottom = map(int, match.groups())
        if left < right and top < bottom and left < width and top < height and right > 0 and bottom > 0:
            nodes[node] = ((left, top, right, bottom), enabled)
    return nodes, parents


def _shutter_branches(node, parents):
    branches = {}
    while node in parents:
        branches[parents[node]] = node
        node = parents[node]
    return branches


def _drawing_order(node) -> int:
    value = node.get("drawing-order", "")
    return int(value) if len(value) <= 10 and value.isascii() and value.isdecimal() else 0


def _is_below_shutter(node, parents, shutter_branches) -> bool:
    # Android drawing order is relative to siblings. Compare the two branches
    # at their common parent inside the same window. Zero means unavailable.
    while parents[node] not in shutter_branches:
        node = parents[node]
    parent = parents[node]
    return parent.tag == "node" and 0 < _drawing_order(node) < _drawing_order(shutter_branches[parent])


def _is_shutter_decoration(node, bounds, shutter: Shutter) -> bool:
    if bounds is None or any(node.get(flag) == "true" for flag in _TOUCH_FLAGS):
        return False
    left, top, right, bottom = bounds
    shutter_left, shutter_top, shutter_right, shutter_bottom = shutter.bounds
    if not (shutter_left <= left < right <= shutter_right and shutter_top <= top < bottom <= shutter_bottom):
        return False
    labels = (_label(node.get(attr, "")) for attr in ("content-desc", "text"))
    return all(not label or label in _SHUTTER_LABELS or _PHOTO_DESC.fullmatch(label) for label in labels)


def _intercepting_control(nodes, parents, shutter_node, shutter_branches, shutter: Shutter) -> str | None:
    x, y = shutter.point
    descendants = set(shutter_node.iter("node"))
    for node, (bounds, _) in nodes.items():
        if node is shutter_node:
            continue
        overlaps = True
        if bounds is not None:
            left, top, right, bottom = bounds
            overlaps = left <= x < right and top <= y < bottom
        # A scrim can enclose the shutter, or put its dismissal caption above the tap.
        if (node in descendants or (overlaps and node in shutter_branches)) and any(
            _TUTORIAL_DISMISS.search(_label(node.get(attr, ""))) for attr in ("content-desc", "text")
        ):
            return "A tutorial dismissal prompt is present near the shutter. Dismiss it and inspect again."
        if not overlaps or node in shutter_branches:
            continue
        package = node.get("package")
        if package and package != CAMERA_PACKAGE:
            if bounds is not None:
                return "Another app window overlaps the shutter point. Dismiss it and inspect again."
            return "Another app window has unknown bounds. Dismiss it and inspect again."
        if node.get("window-id") and node.get("window-id") != shutter_node.get("window-id"):
            return "Another visible window may cover the shutter point. Dismiss it and inspect again."
        if node in descendants:
            if _is_shutter_decoration(node, bounds, shutter):
                continue
        elif _is_below_shutter(node, parents, shutter_branches):
            continue
        if bounds is None:
            return "A visible view has unknown bounds. Dismiss overlays and inspect shutter clearance again."
        return (
            "Another visible view overlaps the shutter point. Drawing order does not establish clearance. "
            "Dismiss tutorials or dialogs and inspect again."
        )
    return None


def _assess_hierarchy(xml: str, width: int, height: int) -> CameraCheck:
    if not xml or len(xml) > 1_000_000 or min(width, height) <= 0:
        return CameraCheck("Camera hierarchy or display bounds unavailable.")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return CameraCheck("Camera hierarchy could not be read.")
    if root.tag != "hierarchy":
        return CameraCheck("Camera hierarchy has an unexpected format.")
    visible, parents = _visible_nodes(root, width, height)
    nodes = {
        node: info for node, info in visible.items()
        if info[0] is not None and node.get("package") == CAMERA_PACKAGE
    }
    labels = {
        node: (_label(node.get("content-desc", "")), _label(node.get("text", "")))
        for node in nodes
    }
    modes = {node: [_mode_label(label) for label in pair] for node, pair in labels.items()}
    selected_modes = set()
    candidates = []
    controls = []
    blocked = False
    for node, (bounds, enabled) in nodes.items():
        description, name = labels[node]
        resource_id = node.get("resource-id", "")
        matched_id = _CAMERA_ID.fullmatch(resource_id)
        resource_name = matched_id[1] if matched_id else ""
        shutter_id = bool(_SHUTTER_ID.fullmatch(resource_name))
        mode_id = bool(_MODE_ID.fullmatch(resource_name))
        photo_desc = bool(_PHOTO_DESC.fullmatch(description))
        bad_control = bool(_STOP_ID.search(resource_name)) or any(
            _STOP_DESC.search(label) or label == "stop"
            for label, (mode, _) in zip(labels[node], modes[node])
            if not mode
        )

        mode_names = {mode for mode, _ in modes[node] if mode}
        if resource_name == "video_button" and not mode_names:
            bad_control = True
        explicit = any(marked for _, marked in modes[node])
        selected = (
            explicit or node.get("selected") == "true" or node.get("checked") == "true"
            or (mode_id and resource_name.startswith("current_mode"))
        )
        if selected and (mode_id or mode_names or any("current mode" in s for s in labels[node])):
            # A selected mode item can hold its label in an unselected child text view.
            if mode_id and not mode_names:
                mode_names = {
                    mode for child in node.iter("node") if child in modes
                    for mode, _ in modes[child] if mode
                }
            selected_modes.update(mode_names or {"unknown"})

        clickable = node.get("clickable") == "true"
        if enabled and bad_control:
            blocked = True
        if enabled and clickable and (photo_desc or shutter_id):
            left, top, right, bottom = bounds
            on_screen = 0 <= left < right <= width and 0 <= top < bottom <= height
            candidate = (
                Shutter(resource_id, description, bounds) if photo_desc and shutter_id and on_screen else None
            )
            candidates.append((node, candidate))
        if photo_desc or shutter_id or bad_control or mode_names or mode_id:
            controls.append((
                not (photo_desc or shutter_id or bad_control),
                f"{resource_id if matched_id else '<no Camera ID>'} "
                f"desc={_safe_label(description)!r} text={_safe_label(name)!r} "
                f"enabled={enabled} clickable={clickable} selected={selected}",
            ))
    summary = tuple(line for _, line in sorted(controls)[:8])
    if len(controls) > len(summary):
        summary += (f"{len(controls) - len(summary)} more Camera controls omitted.",)

    if blocked:
        return CameraCheck("A recording, stop or busy control is active.", controls=summary)
    if selected_modes - {"pro photo"}:
        return CameraCheck(
            f"Selected Camera mode conflicts with Pro Photo ({', '.join(sorted(selected_modes))}).",
            controls=summary,
        )
    approved = [(node, candidate) for node, candidate in candidates if candidate is not None]
    if len(approved) > 1:
        return CameraCheck("Multiple active Camera shutter controls were found.", controls=summary)
    if not approved:
        return CameraCheck(
            "Expected a visible, enabled still-shutter resource with a still-photo description. "
            "Inspect the candidate controls and confirm the idle Pro Photo screen.",
            controls=summary,
        )
    node, shutter = approved[0]
    ancestors = _shutter_branches(node, parents)
    if any(
        parent.tag == "node" and parent.get("package") not in (None, "", CAMERA_PACKAGE)
        for parent in ancestors
    ):
        return CameraCheck("The shutter belongs to an unexpected window.", controls=summary)
    if any(other is not node and other not in ancestors for other, _ in candidates):
        return CameraCheck("Multiple active Camera shutter controls were found.", controls=summary)
    obstruction = _intercepting_control(visible, parents, node, ancestors, shutter)
    if obstruction:
        return CameraCheck(obstruction, controls=summary)
    mode = next(iter(selected_modes), None)
    return CameraCheck("One idle still-photo shutter is ready.", shutter, mode, summary)


def _validated_serial(serial: str) -> str:
    serial = serial.strip()
    if not serial or any(ch.isspace() or not ch.isprintable() for ch in serial):
        raise PhotoError("Supply one attached ADB serial with --serial.")
    return serial


def _connect_device(serial: str):
    import adbutils
    import uiautomator2

    # Passing an AdbDevice bypasses uiautomator2's reconnect/search path for strings.
    return uiautomator2.connect(adbutils.adb.device(serial=serial))


def _attached_device(serial: str):
    try:
        online = adb.run_adb("get-state", timeout=5, serial=serial) == "device"
    except Exception:
        online = False
    if not online:
        raise PhotoError("ADB target is unavailable. Verify the supplied serial is already attached.")
    try:
        return _connect_device(serial)
    except Exception:
        raise PhotoError("ADB is ready, but the Camera UI connection failed.") from None


def _check_camera(device) -> CameraCheck:
    try:
        if device.app_current().get("package") != CAMERA_PACKAGE:
            return CameraCheck("Open stock Samsung Camera directly in Pro Photo.")
        width, height = device.window_size()
        xml = device.dump_hierarchy(root_in_active=False)
        if device.app_current().get("package") != CAMERA_PACKAGE:
            return CameraCheck("Samsung Camera left the foreground during the check.")
        return _assess_hierarchy(xml, width, height)
    except Exception:
        return CameraCheck("Camera UI inspection failed. Check the screen and ADB connection.")


def _report_camera(check: CameraCheck) -> None:
    print(f"Camera {'ready' if check.shutter else 'blocked'}. {check.reason}")
    for line in check.controls:
        print(f"  {line}")
    if check.shutter:
        print("Selected mode is Pro Photo." if check.mode else "Confirm Pro Photo on the phone.")


def _load_media():
    from . import still_media

    return still_media


def _dng_snapshot(media, serial: str, remote_dir: str) -> set[str]:
    try:
        return media.dng_snapshot(serial, remote_dir=remote_dir)
    except Exception:
        raise PhotoError("Could not list DNGs in the selected phone directory over ADB.") from None


def inspect_device(*, serial: str, remote_dir: str | None = None) -> bool:
    serial = _validated_serial(serial)
    media = _load_media()
    device = _attached_device(serial)
    print("ADB target is ready.")
    check = _check_camera(device)
    _report_camera(check)
    remote_dir = media.DEFAULT_REMOTE_DIR if remote_dir is None else remote_dir
    before = _dng_snapshot(media, serial, remote_dir)
    print(f"Phone directory is readable ({len(before)} existing DNGs).")
    pending = _pending_id(_capture_state_dir())
    if pending:
        print(_pending_notice(pending))
        return False
    return check.shutter is not None


def _valid_request_id(request_id) -> bool:
    return (
        isinstance(request_id, str) and _REQUEST_ID.fullmatch(request_id) is not None
        and not request_id.endswith(".")
        and _RESERVED_NAME.fullmatch(request_id.split(".", 1)[0]) is None
    )


def _validate_request_id(request_id: str) -> None:
    if not _valid_request_id(request_id):
        raise PhotoError("Use a safe request ID (1 to 80 letters, digits, dots, hyphens or underscores).")


def _request_path(project_root: Path, request_id: str) -> Path:
    _validate_request_id(request_id)
    base = project_root.resolve() / "captures" / "pro-photo"
    if base.resolve() != base:
        raise PhotoError("The capture directory must be inside the project root without redirects.")
    path = base / request_id
    if os.path.lexists(path):
        raise PhotoError("Request ID already has a local slot. Check its receipt or archive.")
    return path


def _write_receipt(path: Path, receipt: dict) -> None:
    scratch = path.with_suffix(".tmp")
    with scratch.open("w", encoding="utf-8") as file:
        json.dump(receipt, file, indent=2, allow_nan=False)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    scratch.replace(path)


@contextmanager
def _capture_gate(state: Path, *, create: bool = True):
    """Hold one capture for the local user's S25 rig until its transfer ends."""
    if create:
        state.mkdir(parents=True, exist_ok=True)
    try:
        lock = (state / "capture.lock").open("a+b" if create else "r+b")
    except FileNotFoundError:
        if create:
            raise
        if (state / "pending.json").exists():
            raise PhotoError("The local S25 capture lock file is missing. Check local capture state.") from None
        raise PhotoError("There is no local pending capture.") from None
    with lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise PhotoError("Could not claim the local S25 capture lock. Check for an active shot.") from None
        yield  # Closing the descriptor releases the lock, including on process exit.


def _capture_state_dir() -> Path:
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    else:
        local = Path.home() / ".local" / "state"
    return local / "s25u-pro-photo"


def _pending_id(state: Path) -> str | None:
    try:
        with (state / "pending.json").open(encoding="utf-8") as file:
            record = json.load(file)
        request_id = record.get("request_id") if isinstance(record, dict) else None
        if _valid_request_id(request_id):
            return request_id
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        pass
    raise PhotoError("The local pending capture record is unreadable. Check local capture state.")


def _pending_notice(request_id: str) -> str:
    return f"Pending S25 request {request_id}. Account for the prior shot, then run reconcile."


def _used_id_path(state: Path, request_id: str) -> Path:
    return state / "used-ids" / request_id.casefold()


def _reserve_shutter(state: Path, request_id: str) -> None:
    marker = _used_id_path(state, request_id)
    try:
        marker.parent.mkdir(exist_ok=True)
        with marker.open("xb") as file:
            file.write(request_id.encode("ascii"))
            file.flush()
            os.fsync(file.fileno())
        _write_receipt(state / "pending.json", {"request_id": request_id})
    except OSError:
        raise PhotoError("Could not persist the local shutter reservation.") from None


def reconcile(*, request_id: str, confirm_accounted: bool) -> None:
    _validate_request_id(request_id)
    if confirm_accounted is not True:
        raise PhotoError("Confirm you have accounted for the previous shot.")
    state = _capture_state_dir()
    with _capture_gate(state, create=False):
        pending = _pending_id(state)
        if pending is None:
            raise PhotoError("There is no local pending capture.")
        if request_id != pending:
            raise PhotoError("Supply the exact pending request ID.")
        if not _used_id_path(state, request_id).is_file():
            raise PhotoError("The local used-ID record is missing. Check local capture state.")
        (state / "pending.json").unlink()
    _print_completed(f"Reconciled request {request_id}. Its ID remains reserved.")


def _positive_number(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _dng_metadata(source: Path) -> tuple[float | None, float | None]:
    try:
        with tifffile.TiffFile(source) as dng:
            tags = dng.pages[0].tags
            exif = tags.valueof(34665)
            exif = exif if isinstance(exif, dict) else {}
            exposure = exif.get("ExposureTime", tags.valueof(33434))
            iso = exif.get("ISOSpeedRatings", exif.get(
                "PhotographicSensitivity", exif.get("ISOSpeed", tags.valueof(34855))
            ))
    except Exception:
        return None, None  # Metadata is optional. Image decoding is checked separately.
    if isinstance(exposure, tuple):
        try:
            numerator, denominator = exposure
            exposure = numerator / denominator
        except (ValueError, TypeError, ZeroDivisionError):
            exposure = None
    if isinstance(iso, tuple) and len(iso) == 1:
        iso = iso[0]
    return _positive_number(exposure), _positive_number(iso)


_CAPTURE_ERROR = {
    "armed": ("blocked_before_shutter", "Camera recheck failed before shutter."),
    "dispatching": ("shutter_outcome_unknown", "The shutter command outcome is unknown."),
    "shutter_sent": ("collection_failed", "Could not archive exactly one finalized new DNG."),
    "dng_archived": ("conversion_failed", "The green TIFF conversion or receipt update failed."),
}


def _collection_failure(error: BaseException, fallback: str) -> str:
    if isinstance(error, TimeoutError):
        return "Timed out while waiting for or verifying one finalized new DNG."
    if isinstance(error, FileExistsError):
        return "A local DNG archive file already exists for this request."
    # The media contract uses ordinary exceptions. Recognize its reasons without exposing paths.
    reasons = (
        ("Expected one new handset DNG but found ", "More than one new handset DNG appeared."),
        ("New handset DNG changed or disappeared", "The new handset DNG changed or disappeared."),
        ("Handset DNG metadata changed", "The handset DNG metadata changed during transfer."),
        ("Handset DNG SHA-256 changed", "The handset DNG checksum changed during transfer."),
        ("Pulled DNG SHA-256 does not match", "The archived copy's checksum did not match the handset."),
        ("Pulled DNG is ", "The archived copy's size did not match the handset."),
    )
    message = str(error)
    return next((reason for prefix, reason in reasons if message.startswith(prefix)), fallback)


def capture(
    *, serial: str, request_id: str, exposure_s: float, remote_dir: str | None = None,
    project_root: Path = DEFAULT_PROJECT_ROOT,
) -> Path:
    serial = _validated_serial(serial)
    if not math.isfinite(exposure_s) or exposure_s <= 0:
        raise PhotoError("Expected exposure must be a positive, finite number of seconds.")
    archive = _request_path(Path(project_root), request_id)
    try:
        import imagecodecs  # Required for the existing 12-bit DNG decoder.
    except ImportError:
        raise PhotoError("Install imagecodecs for 12-bit DNG conversion before capture.") from None

    media = _load_media()
    remote_dir = media.DEFAULT_REMOTE_DIR if remote_dir is None else remote_dir
    state = _capture_state_dir()
    with _capture_gate(state):
        pending = _pending_id(state)
        if pending:
            raise PhotoError(_pending_notice(pending))
        if os.path.lexists(_used_id_path(state, request_id)):
            raise PhotoError("Request ID already has a local S25 reservation. Use a new request ID.")
        receipt_path, receipt = _capture_request(
            media, serial=serial, archive=archive, exposure_s=exposure_s,
            remote_dir=remote_dir, state=state,
        )
        try:
            (state / "pending.json").unlink(missing_ok=True)
        except OSError:
            raise PhotoError(f"Capture archived. {_pending_notice(request_id)} Receipt {receipt_path}") from None
    _report_success(receipt_path, receipt)
    return receipt_path


def _capture_request(
    media, *, serial: str, archive: Path, exposure_s: float, remote_dir: str, state: Path,
):
    device = _attached_device(serial)
    initial = _check_camera(device)
    if not initial.shutter:
        _report_camera(initial)
        raise PhotoError("Camera preflight blocked the shutter.")
    before = _dng_snapshot(media, serial, remote_dir)
    archive.parent.mkdir(parents=True, exist_ok=True)
    try:
        archive.mkdir()
    except FileExistsError:
        raise PhotoError("Request ID already has a local slot. Check its receipt or archive.") from None

    receipt_path = archive / "receipt.json"
    receipt = {
        "request_id": archive.name,
        "state": "armed",
        "expected_exposure_s": exposure_s,
        "actual_exposure_s": None,
        "actual_iso": None,
    }
    # Retain the exclusive slot even on interruption, when an armed receipt is inconclusive.
    try:
        _write_receipt(receipt_path, receipt)
    except OSError:
        raise PhotoError(f"Could not save the armed receipt. Shutter blocked. Slot {archive}") from None

    phase = "armed"
    reservation_saved = False
    try:
        _reserve_shutter(state, archive.name)
        reservation_saved = True
        current = _check_camera(device)
        if current.shutter != initial.shutter or current.mode != initial.mode:
            _report_camera(current)
            raise PhotoError("The Camera shutter or mode changed after preflight.")
        phase = "dispatching"
        current.shutter.tap(serial)
        phase = "shutter_sent"
        receipt["state"] = phase
        _write_receipt(receipt_path, receipt)
        pulled = media.collect_one_dng(
            before, serial=serial, archive_dir=archive, exposure_s=exposure_s, remote_dir=remote_dir,
        )
        receipt["dng"] = {
            "path": pulled.path.resolve().relative_to(archive).as_posix(),
            "size_bytes": pulled.size,
            "sha256": pulled.sha256,
        }
        phase = "dng_archived"
        exposure, iso = _dng_metadata(pulled.path)
        receipt.update(state=phase, actual_exposure_s=exposure, actual_iso=iso)
        _write_receipt(receipt_path, receipt)
        tiff = write_green_tiff(pulled.path, archive / "green.tif")
        receipt.update(state="complete", green_tiff=tiff.name)
        _write_receipt(receipt_path, receipt)
    except (Exception, KeyboardInterrupt) as error:
        failure_state, reason = _CAPTURE_ERROR[phase]
        if phase == "armed" and isinstance(error, PhotoError):
            reason = str(error)
        elif phase == "shutter_sent":
            reason = _collection_failure(error, reason)
        receipt.update(state=failure_state, detail=reason)
        notice = f" {_pending_notice(archive.name)}" if phase != "armed" else ""
        if phase == "armed" and reservation_saved:
            try:
                (state / "pending.json").unlink(missing_ok=True)
            except OSError:
                notice = f" Local reservation clearance failed. {_pending_notice(archive.name)}"
        try:
            _write_receipt(receipt_path, receipt)
        except OSError:
            raise PhotoError(f"{reason}{notice} Receipt update failed. Check slot {archive}") from None
        raise PhotoError(f"{reason}{notice} Receipt {receipt_path}") from None
    return receipt_path, receipt


def _report_success(receipt_path: Path, receipt: dict) -> None:
    exposure, iso = receipt["actual_exposure_s"], receipt["actual_iso"]
    measured = f"{exposure:g} s" if exposure is not None else "unknown"
    sensitivity = f"{iso:g}" if iso is not None else "unknown"
    _print_completed(
        f"Archived {receipt['dng']['path']} and wrote {receipt['green_tiff']}.\n"
        f"Expected exposure {receipt['expected_exposure_s']:g} s. "
        f"DNG exposure {measured}. DNG ISO {sensitivity}.\n"
        f"Receipt {receipt_path}"
    )


def _print_completed(message: str) -> None:
    try:
        print(message, flush=True)
    except (OSError, UnicodeError):
        # A closed Windows pipe can produce EINVAL. Keep the durable result successful.
        try:
            with open(os.devnull, "w") as sink:
                os.dup2(sink.fileno(), sys.stdout.fileno())
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="Report shutter and DNG directory readiness")
    shot = commands.add_parser(
        "capture", help="Authorize one shutter press",
        description="Open Pro Photo at 1x with RAW enabled. Set ISO, shutter and focus by hand. "
                    "Run capture to confirm that setup and authorize one shutter press. "
                    "Leave the phone idle while the command runs.",
    )
    for command in (inspect, shot):
        command.add_argument("--serial", required=True, help="Already attached ADB serial")
        command.add_argument("--remote-dir", help="DNG directory (default /sdcard/DCIM/Camera)")
    shot.add_argument("--request-id", required=True, help="Unique local identifier for this shot")
    shot.add_argument("--exposure-s", required=True, type=float, help="Manually set shutter seconds")
    shot.add_argument("--project-root", type=Path, default=DEFAULT_PROJECT_ROOT)
    recovery = commands.add_parser(
        "reconcile", help="Clear a pending request after accounting for its shot",
        description="Check the prior shot and its receipt before clearing its local pending state.",
    )
    recovery.add_argument("--request-id", required=True, help="Exact pending request ID")
    recovery.add_argument(
        "--confirm-accounted", required=True, action="store_true",
        help="Confirm you accounted for the previous shot",
    )
    options = vars(parser.parse_args(argv))
    command = options.pop("command")
    try:
        if command == "inspect":
            return 0 if inspect_device(**options) else 1
        if command == "reconcile":
            reconcile(**options)
        else:
            capture(**options)
        return 0
    except PhotoError as error:
        print(f"{command.capitalize()} failed. {error}", file=sys.stderr)
        return 1
    except (ImportError, OSError):
        print(f"{command.capitalize()} failed. Check local dependencies and file access.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"{command.capitalize()} interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
