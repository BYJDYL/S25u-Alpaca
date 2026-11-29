import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import numpy as np
import tifffile


SCRIPTS = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(SCRIPTS.parent), *sys.path]):
    photo = import_module(f"{SCRIPTS.name}.pro_photo")

PACKAGE = "com.sec.android.app.camera"
SERIAL = "192.0.2.42:5555"
REMOTE = "/sdcard/DCIM/Camera"
WIDTH, HEIGHT = 1080, 2340


def control(resource, *, desc="", text="", bounds="[450,1800][630,1980]", **attributes):
    return ET.Element("node", {
        "package": PACKAGE,
        "resource-id": f"{PACKAGE}:id/{resource}",
        "content-desc": desc,
        "text": text,
        "bounds": bounds,
        "enabled": "true",
        "visible-to-user": "true",
        "clickable": "true",
        **attributes,
    })


def shutter(**attributes):
    return control("center_button_container", desc="Take a picture", **attributes)


def hierarchy(*controls):
    root = ET.Element("hierarchy", {"rotation": "0"})
    window = control("window", bounds=f"[0,0][{WIDTH},{HEIGHT}]", clickable="false")
    window.extend(controls)
    root.append(window)
    return ET.tostring(root, encoding="unicode")


def make_dng(path, *, exif=True):
    pixels = np.array([[[250, 3, 55], [312, 12, 400]]], dtype=np.uint16)
    strips = (
        np.packbits((row.reshape(-1, 1) >> np.arange(11, -1, -1)) & 1).tobytes()
        for row in pixels
    )
    tags = [(50706, "B", 4, b"\x01\x06\x00\x00", False)]
    if exif:
        tags.append((65000, "I", 1, 0, False))
    tifffile.imwrite(
        path, strips, shape=pixels.shape, dtype=pixels.dtype, byteorder="<",
        photometric=tifffile.PHOTOMETRIC.LINEAR_RAW, planarconfig="contig",
        bitspersample=12, rowsperstrip=1, metadata=None, extratags=tags,
    )
    if exif:
        # Add a real EXIF IFD. tifffile does not write nested EXIF IFDs itself.
        with tifffile.TiffFile(path) as tiff:
            offset = tiff.pages[0].tags[65000].offset
        with path.open("r+b") as file:
            file.seek(0, 2)
            if file.tell() % 2:
                file.write(b"\0")
            ifd = file.tell()
            file.write(struct.pack(
                "<HHHIIHHIIIII", 2,
                33434, 5, 1, ifd + 30, 34855, 3, 1, 800, 0, 3, 2,
            ))
            file.seek(offset)
            file.write(struct.pack("<HHII", 34665, 4, 1, ifd))
    return path.read_bytes()


class CameraSelectorTests(unittest.TestCase):
    def check(self, *nodes):
        return photo._assess_hierarchy(hierarchy(*nodes), WIDTH, HEIGHT)

    def test_exact_photo_descriptions_and_resource_identity(self):
        for desc in ("Take picture", "Take a picture", "Take photo", "Capture a still image"):
            with self.subTest(desc=desc):
                approved = self.check(control("photo_shutter_button", desc=desc))
                self.assertEqual(approved.shutter.resource_id, f"{PACKAGE}:id/photo_shutter_button")
                self.assertIsNone(approved.mode)

    def test_rejects_unsupported_or_unavailable_controls(self):
        for node in (
            control("center_button_container"),
            control("center_button_container", desc="Take a picture later"),
            control("center_button_container", text="Take a picture"),
            control("unrelated_control", desc="Take a picture"),
            shutter(**{"resource-id": "other.app:id/center_button_container"}),
            shutter(**{"package": "other.app"}),
            shutter(clickable="false"),
            shutter(enabled="false"),
            shutter(**{"visible-to-user": "false"}),
            shutter(**{"display-id": "1"}),
            shutter(bounds="[2000,1800][2200,1980]"),
            shutter(bounds="[450,1800][450,1980]"),
        ):
            with self.subTest(attributes=node.attrib):
                self.assertIsNone(self.check(node).shutter)

    def test_paused_or_video_controls_block_even_with_still_description_present(self):
        for blocker in (
            control("stop_button"),
            control("record_button", clickable="false"),
            control("recording_time", text="00:01"),
            control("secondary_button", desc="Start recording"),
            control("secondary_button", desc="Start video"),
            control("video_shutter_button"),
            control("video_snapshot_button", desc="Take a picture"),
            control("countdown"),
        ):
            with self.subTest(attributes=blocker.attrib):
                check = self.check(shutter(), blocker)
                self.assertIsNone(check.shutter)
                self.assertIn("recording, stop or busy", check.reason)
        self.assertIsNone(self.check(control("video_snapshot_button", desc="Take a picture")).shutter)

    def test_controls_and_foreign_descendants_at_tap_point_block_shutter(self):
        for overlay in (
            control("got_it", text="Got it"),
            control("permission_allow_button", text="Allow", package="com.android.permissioncontroller"),
            control("overlay", bounds="[-30,1780][545,1990]", clickable="false",
                    **{"long-clickable": "true"}),
        ):
            with self.subTest(overlay=overlay.attrib):
                check = self.check(shutter(), overlay)
                self.assertIsNone(check.shutter)
                self.assertIn("overlaps the shutter point", check.reason)

    def test_another_visible_window_can_block_shutter(self):
        root = ET.fromstring(hierarchy(shutter()))
        overlay = control(
            "dialog", package="com.android.permissioncontroller", clickable="false", enabled="false",
        )
        root.append(overlay)
        check = photo._assess_hierarchy(ET.tostring(root, encoding="unicode"), WIDTH, HEIGHT)
        self.assertIsNone(check.shutter)
        self.assertIn("Another app window", check.reason)

    def test_unrelated_higher_and_uncertain_views_block_shutter(self):
        for attributes in ({}, {"drawing-order": "0"}, {"drawing-order": "2"}, {"drawing-order": "3"}):
            with self.subTest(attributes=attributes):
                overlay = control("view", clickable="false", **attributes)
                check = self.check(shutter(**{"drawing-order": "2"}), overlay)
                self.assertIsNone(check.shutter)
                self.assertIn("Drawing order does not establish clearance", check.reason)

    def test_preview_background_is_lower_at_its_common_parent(self):
        preview = control(
            "preview_container", bounds=f"[0,0][{WIDTH},{HEIGHT}]", clickable="false",
            **{"class": "android.widget.FrameLayout", "drawing-order": "1"},
        )
        preview.append(control(
            "preview", bounds=f"[0,0][{WIDTH},{HEIGHT}]",
            **{"class": "android.view.SurfaceView", "drawing-order": "5"},
        ))
        camera_controls = control(
            "bottom_controls", bounds=f"[0,1700][{WIDTH},2200]", clickable="false",
            **{"drawing-order": "2"},
        )
        camera_controls.append(shutter(**{"drawing-order": "1"}))
        check = self.check(camera_controls, preview)
        self.assertIsNotNone(check.shutter)

        # The child order is unchanged, but its branch is now above the shutter.
        preview.set("drawing-order", "3")
        self.assertIsNone(self.check(camera_controls, preview).shutter)

    def test_visible_view_with_unusable_bounds_blocks_shutter(self):
        overlay = control("overlay", bounds="", clickable="false")
        check = self.check(shutter(**{"drawing-order": "2"}), overlay)
        self.assertIsNone(check.shutter)
        self.assertIn("unknown bounds", check.reason)

    def test_legitimate_camera_shutter_ancestors_and_labels_are_allowed(self):
        container = control("center_button_container")
        button = control("shutter_button", desc="Take a picture")
        button.append(control("label", desc="Take a picture", clickable="false"))
        button.append(control(
            "shutter_ring", bounds="[490,1840][590,1940]", clickable="false",
            **{"class": "android.widget.ImageView"},
        ))
        container.append(button)
        unrelated = control("settings", bounds="[800,1800][900,1900]")
        check = self.check(container, unrelated)
        self.assertEqual(check.shutter.resource_id, f"{PACKAGE}:id/shutter_button")

        button.append(control("scrim", desc="Tap anywhere to dismiss", clickable="false"))
        self.assertIsNone(self.check(container, unrelated).shutter)

    def test_contradictory_mode_and_unknown_selected_mode(self):
        selected_container = control("mode_item_container", selected="true")
        selected_container.append(control("mode_text", text="Video"))
        for wrong in (
            control("mode_text", text="Photo", selected="true"),
            control("mode_text", desc="Pro Video, selected, 3 of 9"),
            control("mode_button", text="Video", checked="true"),
            control("current_mode_name", text="Photo"),
            control("mode_item", text="Some unrecognized mode", selected="true"),
            selected_container,
        ):
            with self.subTest(attributes=wrong.attrib):
                check = self.check(shutter(), control("mode_text", desc="Pro, Selected"), wrong)
                self.assertIsNone(check.shutter)
                self.assertIn("mode conflicts", check.reason)

    def test_available_unselected_photo_and_video_modes_are_not_conflicts(self):
        check = self.check(
            shutter(), control("mode_text", text="Pro", selected="true", bounds="[460,1700][600,1750]"),
            control("mode_text", desc="Video, not selected", bounds="[620,1700][750,1750]"),
            control("mode_text", text="Photo", bounds="[290,1700][440,1750]"),
        )
        self.assertIsNotNone(check.shutter)
        self.assertEqual(check.mode, "pro photo")

    def test_samsung_shooting_mode_item_buttons_with_label_on_child(self):
        for resource in ("shooting_mode_item_button", "shooting_mode_item_button_full"):
            for label, allowed in (("Pro", True), ("Photo", False), ("Pro Video", False)):
                with self.subTest(resource=resource, label=label):
                    mode_bounds = "[460,1700][600,1750]"
                    item = control(resource, selected="true", bounds=mode_bounds)
                    item.append(control("mode_text", text=label, clickable="false", bounds=mode_bounds))
                    check = self.check(shutter(), item)
                    self.assertEqual(check.shutter is not None, allowed)
                    self.assertEqual(check.mode, "pro photo" if allowed else None)

    def test_duplicate_and_unidentified_active_shutters(self):
        for other in (
            shutter(), control("shutter_button"), control("shutter_button", desc="Take photo"),
        ):
            with self.subTest(attributes=other.attrib):
                check = self.check(shutter(), other)
                self.assertIsNone(check.shutter)
                self.assertIn("Multiple active", check.reason)

    def test_u2_connector_uses_already_targeted_adb_object(self):
        handle = object()
        selector = Mock(return_value=handle)
        connect = Mock(return_value="device")
        with patch.dict(sys.modules, {
            "adbutils": SimpleNamespace(adb=SimpleNamespace(device=selector)),
            "uiautomator2": SimpleNamespace(connect=connect),
        }):
            self.assertEqual(photo._connect_device(SERIAL), "device")
        selector.assert_called_once_with(serial=SERIAL)
        connect.assert_called_once_with(handle)


class CaptureCommandTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.archive = self.root / "captures" / "pro-photo" / "indoor-01"
        self.receipt = self.archive / "receipt.json"
        self.state = self.root / "user-state"
        self.pending = self.state / "pending.json"
        self.start_patch(photo, "_capture_state_dir", return_value=self.state)
        self.device = Mock(spec=["app_current", "dump_hierarchy", "window_size"])
        self.device.app_current.return_value = {"package": PACKAGE}
        self.device.window_size.return_value = (WIDTH, HEIGHT)
        self.device.dump_hierarchy.return_value = hierarchy(shutter())
        self.media = SimpleNamespace(
            DEFAULT_REMOTE_DIR=REMOTE,
            dng_snapshot=Mock(side_effect=self.snapshot),
            collect_one_dng=Mock(side_effect=self.collect),
        )
        self.connect = self.start_patch(photo, "_connect_device", return_value=self.device)
        self.adb = self.start_patch(photo.adb, "run_adb", side_effect=self.run_adb)
        self.start_patch(photo, "_load_media", return_value=self.media)
        self.events = []
        self.before = {f"{REMOTE}/previous.dng"}
        self.original = make_dng(self.root / "reference.dng")

    def start_patch(self, *args, **kwargs):
        patcher = patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def snapshot(self, serial, *, remote_dir):
        self.assertFalse(self.archive.exists())
        self.events.append("snapshot")
        return self.before

    def collect(self, before, *, serial, archive_dir, exposure_s, remote_dir):
        self.assertEqual(self.read_receipt()["state"], "shutter_sent")
        self.events.append("collect")
        path = archive_dir / "new-frame.DNG"
        path.write_bytes(self.original)
        return SimpleNamespace(
            path=path, remote_path=f"{remote_dir}/{path.name}",
            size=len(self.original), sha256=hashlib.sha256(self.original).hexdigest(),
        )

    def run_adb(self, *args, serial, timeout):
        if args == ("get-state",):
            return "device"
        self.assertEqual(args, ("shell", "input", "tap", "540", "1890"))
        self.assertEqual(serial, SERIAL)
        self.assertEqual(self.read_receipt()["state"], "armed")
        self.assertEqual(json.loads(self.pending.read_text())["request_id"], self.archive.name)
        self.events.append("tap")
        return ""

    def read_receipt(self):
        return json.loads(self.receipt.read_text(encoding="utf-8"))

    def cli(
        self, command="capture", *, serial=SERIAL, request_id="indoor-01",
        exposure="2", extra=(), project_root=None,
    ):
        args = [command, "--serial", serial, *extra]
        if command == "capture":
            args += [
                "--request-id", request_id, f"--exposure-s={exposure}",
                "--project-root", str(project_root or self.root),
            ]
        return self.invoke(args)

    def reconcile(self, request_id, *, confirm=True):
        args = ["reconcile", "--request-id", request_id]
        if confirm:
            args.append("--confirm-accounted")
        return self.invoke(args)

    def invoke(self, args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = photo.main(args)
            except SystemExit as error:
                code = error.code
        return code, out.getvalue(), err.getvalue()

    def test_one_shot_archives_original_and_separates_expected_from_measured_exposure(self):
        remote_dir = "/sdcard/Custom Camera"
        code, out, err = self.cli(serial=f" {SERIAL} ", extra=("--remote-dir", remote_dir))
        self.assertEqual(code, 0, err)
        self.assertEqual(self.events, ["snapshot", "tap", "collect"])
        self.connect.assert_called_once_with(SERIAL)
        self.assertEqual(self.device.dump_hierarchy.call_args_list, [call(root_in_active=False)] * 2)
        self.assertEqual(self.adb.call_args_list, [
            call("get-state", timeout=5, serial=SERIAL),
            call("shell", "input", "tap", "540", "1890", timeout=5, serial=SERIAL),
        ])
        self.media.dng_snapshot.assert_called_once_with(SERIAL, remote_dir=remote_dir)
        self.media.collect_one_dng.assert_called_once_with(
            self.before, serial=SERIAL, archive_dir=self.archive, exposure_s=2.0, remote_dir=remote_dir,
        )
        self.assertEqual((self.archive / "new-frame.DNG").read_bytes(), self.original)
        np.testing.assert_array_equal(tifffile.imread(self.archive / "green.tif"), [[48, 192]])
        self.assertEqual(self.read_receipt(), {
            "request_id": "indoor-01", "state": "complete", "expected_exposure_s": 2.0,
            "actual_exposure_s": 1.5, "actual_iso": 800, "green_tiff": "green.tif",
            "dng": {"path": "new-frame.DNG", "size_bytes": len(self.original),
                    "sha256": hashlib.sha256(self.original).hexdigest()},
        })
        self.assertIn("Expected exposure 2 s. DNG exposure 1.5 s. DNG ISO 800.", out)
        self.assertNotIn(SERIAL, out + err + self.receipt.read_text(encoding="utf-8"))
        self.assertEqual(
            set(self.archive.iterdir()),
            {self.receipt, self.archive / "green.tif", self.archive / "new-frame.DNG"},
        )
        self.assertFalse((self.root / "nina-inbox").exists())
        self.assertFalse(self.pending.exists())

    def test_missing_exif_is_reported_as_unknown(self):
        self.original = make_dng(self.root / "no-exif.dng", exif=False)
        code, out, err = self.cli()
        self.assertEqual(code, 0, err)
        receipt = self.read_receipt()
        self.assertEqual(receipt["expected_exposure_s"], 2.0)
        self.assertIsNone(receipt["actual_exposure_s"])
        self.assertIsNone(receipt["actual_iso"])
        self.assertIn("DNG exposure unknown. DNG ISO unknown.", out)

    def test_inspect_reports_bounded_redacted_controls_without_shutter(self):
        self.device.dump_hierarchy.return_value = hierarchy(
            control("center_button_container", desc=f"private label {SERIAL}"),
            control("unrelated", text="unrelated private label"),
            *(control(f"night_mode_{i}", text="Night") for i in range(12)),
        )
        code, out, err = self.cli("inspect")
        self.assertNotEqual(code, 0)
        self.assertIn("ADB target is ready", out)
        self.assertIn("Camera blocked", out)
        self.assertIn("center_button_container", out)
        self.assertIn("redacted", out)
        self.assertIn("more Camera controls omitted", out)
        self.assertIn("1 existing DNGs", out)
        self.assertNotIn(SERIAL, out + err)
        self.assertNotIn("private label", out + err)
        self.assertNotIn("previous.dng", out + err)
        self.assertNotIn("<hierarchy", out + err)
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()
        self.assertFalse(self.archive.exists())

    def test_inspect_ready_without_selected_mode_asks_for_operator_confirmation(self):
        code, out, err = self.cli("inspect")
        self.assertEqual(code, 0, err)
        self.assertIn("Camera ready", out)
        self.assertIn("Confirm Pro Photo", out)
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()

    def test_wrong_foreground_does_not_read_non_camera_hierarchy(self):
        self.device.app_current.return_value = {"package": "another.app"}
        code, out, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("Open stock Samsung Camera directly in Pro Photo", out + err)
        self.device.dump_hierarchy.assert_not_called()
        self.media.dng_snapshot.assert_not_called()
        self.media.collect_one_dng.assert_not_called()
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.assertFalse(self.archive.exists())

    def test_ambiguous_shutter_wrong_mode_overlay_and_video_block_before_arming(self):
        for other in (
            shutter(), control("mode_text", text="Photo", selected="true"),
            control("got_it", text="Got it"),
            control("allow", text="Allow", package="com.android.permissioncontroller"),
            control("video_action", desc="Start video"),
        ):
            with self.subTest(attributes=other.attrib):
                self.device.dump_hierarchy.return_value = hierarchy(shutter(), other)
                code, _, _ = self.cli()
                self.assertNotEqual(code, 0)
                self.assertFalse(self.archive.exists())
                self.assertFalse(self.pending.exists())
        self.assertTrue(all(args.args == ("get-state",) for args in self.adb.call_args_list))
        self.media.dng_snapshot.assert_not_called()
        self.media.collect_one_dng.assert_not_called()

    def test_failed_before_listing_leaves_request_unused(self):
        self.media.dng_snapshot.side_effect = TimeoutError(f"offline {SERIAL}")
        code, out, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("Could not list DNGs", err)
        self.assertNotIn(SERIAL, out + err)
        self.assertFalse(self.archive.exists())
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)

    def test_shutter_bounds_change_after_arming_blocks_dispatch(self):
        self.device.dump_hierarchy.side_effect = [
            hierarchy(shutter()), hierarchy(shutter(bounds="[500,1800][680,1980]")),
        ]
        code, _, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("changed after preflight", err)
        self.assertEqual(self.read_receipt()["state"], "blocked_before_shutter")
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.events, ["snapshot"])
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()

    def test_passive_tutorial_on_final_recheck_blocks_dispatch(self):
        button = shutter(**{"drawing-order": "2"})
        tutorial = control(
            "tutorial_scrim", desc="Tap anywhere to dismiss", bounds="[0,1700][1080,2200]",
            clickable="false",
            **{"class": "android.view.View", "drawing-order": "3", "long-clickable": "false",
               "scrollable": "false", "checkable": "false"},
        )
        self.device.dump_hierarchy.side_effect = [hierarchy(button), hierarchy(button, tutorial)]
        code, out, _ = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("Another visible view overlaps the shutter point", out)
        self.assertEqual(self.read_receipt()["state"], "blocked_before_shutter")
        self.assertFalse(self.pending.exists())
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()

    def assert_tutorial_blocks_final_recheck(self, covered):
        self.device.dump_hierarchy.side_effect = [hierarchy(shutter()), covered]
        code, out, _ = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("tutorial dismissal prompt", out)
        self.assertEqual(self.read_receipt()["state"], "blocked_before_shutter")
        self.assertFalse(self.pending.exists())
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()

    def test_shutter_child_scrim_with_caption_above_center_blocks_dispatch(self):
        button = shutter()
        scrim = control("tutorial_scrim", clickable="false", **{"class": "android.view.View"})
        scrim.append(control(
            "tutorial_caption", text="Tap anywhere to dismiss",
            clickable="false", bounds="[470,1810][610,1860]",
        ))
        button.append(scrim)
        self.assert_tutorial_blocks_final_recheck(hierarchy(button))

    def test_tutorial_scrim_wrapping_shutter_blocks_dispatch(self):
        scrim = control(
            "tutorial_scrim", desc="Tap anywhere to dismiss", bounds=f"[0,0][{WIDTH},{HEIGHT}]",
            clickable="false", **{"class": "android.view.View"},
        )
        scrim.append(shutter())
        self.assert_tutorial_blocks_final_recheck(hierarchy(scrim))

    def test_armed_ui_failure_keeps_slot_and_issues_no_shutter(self):
        self.device.dump_hierarchy.side_effect = [hierarchy(shutter()), RuntimeError(SERIAL)]
        self.assertNotEqual(self.cli()[0], 0)
        self.assertEqual(self.read_receipt()["state"], "blocked_before_shutter")
        self.assertNotIn(SERIAL, self.receipt.read_text(encoding="utf-8"))
        self.assertNotEqual(self.cli()[0], 0)
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()
        self.assertFalse(self.pending.exists())
        self.device.dump_hierarchy.side_effect = None
        self.archive = self.archive.with_name("after-preflight")
        self.receipt = self.archive / "receipt.json"
        code, _, err = self.cli(request_id="after-preflight")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read_receipt()["state"], "complete")

    def test_failure_to_write_armed_receipt_blocks_shutter(self):
        with patch.object(photo, "_write_receipt", side_effect=OSError("disk full")):
            code, _, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("Could not save the armed receipt", err)
        self.assertTrue(self.archive.is_dir())
        self.assertNotEqual(self.cli()[0], 0)
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()

    def test_reuse_of_completed_request_issues_no_further_calls(self):
        self.assertEqual(self.cli()[0], 0)
        receipt = self.receipt.read_bytes()
        code, _, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("already has a local slot", err)
        repeated, _, cross_root_error = self.cli(
            request_id="INDOOR-01", project_root=self.root / "another-project",
        )
        self.assertNotEqual(repeated, 0)
        self.assertIn("already has a local S25 reservation", cross_root_error)
        self.assertEqual(self.receipt.read_bytes(), receipt)
        self.assertEqual(self.events, ["snapshot", "tap", "collect"])
        self.assertEqual(self.adb.call_count, 2)

    def test_competing_request_slot_is_preserved(self):
        def competing_snapshot(*args, **kwargs):
            self.archive.mkdir(parents=True)
            self.receipt.write_text("competing receipt", encoding="utf-8")
            return self.before

        self.media.dng_snapshot.side_effect = competing_snapshot
        code, _, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("already has a local slot", err)
        self.assertEqual(self.receipt.read_text(encoding="utf-8"), "competing receipt")
        self.adb.assert_called_once_with("get-state", timeout=5, serial=SERIAL)
        self.media.collect_one_dng.assert_not_called()

    def test_user_gate_blocks_other_roots_and_serial_aliases_during_baseline_and_transfer(self):
        competing_root = self.root / "other-workspace"

        def competing_request_then(step):
            def run(*args, **kwargs):
                code, _, err = self.cli(
                    request_id="other-shot", project_root=competing_root, serial="another-serial",
                )
                self.assertNotEqual(code, 0)
                self.assertIn("local S25 capture lock", err)
                return step(*args, **kwargs)
            return run

        self.media.dng_snapshot.side_effect = competing_request_then(self.snapshot)
        self.media.collect_one_dng.side_effect = competing_request_then(self.collect)
        code, _, err = self.cli()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.adb.call_count, 2)
        self.assertEqual(self.events, ["snapshot", "tap", "collect"])
        self.assertFalse(competing_root.exists())
        with photo._capture_gate(self.state):
            pass  # A later caller can acquire the same lock file.

    def test_disconnect_after_tap_attempt_never_repeats(self):
        self.adb.side_effect = ["device", RuntimeError(f"lost ADB transport {SERIAL}")]
        code, out, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("shutter command outcome is unknown", err)
        self.assertEqual(self.read_receipt()["state"], "shutter_outcome_unknown")
        self.assertNotIn(SERIAL, out + err + self.receipt.read_text(encoding="utf-8"))
        self.assertNotEqual(self.cli()[0], 0)
        code, _, err = self.cli(
            request_id="new-id", serial="another-serial", project_root=self.root / "alternative",
        )
        self.assertNotEqual(code, 0)
        self.assertIn("Pending S25 request indoor-01", err)
        self.assertEqual(json.loads(self.pending.read_text()), {"request_id": "indoor-01"})
        self.assertEqual(self.adb.call_count, 2)
        self.media.collect_one_dng.assert_not_called()

    def test_reconciliation_checks_exact_id_and_confirmation_and_keeps_original_id_used(self):
        self.adb.side_effect = ["device", RuntimeError("lost ADB reply")]
        self.assertNotEqual(self.cli()[0], 0)
        original_receipt = self.receipt.read_bytes()
        original_pending = self.pending.read_bytes()
        for request_id, confirm in (("different-id", True), ("INDOOR-01", True), ("indoor-01", False)):
            with self.subTest(request_id=request_id, confirm=confirm):
                self.assertNotEqual(self.reconcile(request_id, confirm=confirm)[0], 0)
                self.assertEqual(self.pending.read_bytes(), original_pending)
                self.assertEqual(self.receipt.read_bytes(), original_receipt)
        with photo._capture_gate(self.state):
            self.assertNotEqual(self.reconcile("indoor-01")[0], 0)
        self.assertEqual(self.pending.read_bytes(), original_pending)

        code, out, err = self.reconcile("indoor-01")
        self.assertEqual(code, 0, err)
        self.assertIn("Its ID remains reserved", out)
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.receipt.read_bytes(), original_receipt)
        alternative = self.root / "other-workspace"
        code, _, err = self.cli(request_id="indoor-01", project_root=alternative)
        self.assertNotEqual(code, 0)
        self.assertIn("already has a local S25 reservation", err)
        self.assertEqual(self.adb.call_count, 2)
        self.media.collect_one_dng.assert_not_called()

        self.archive = alternative / "captures" / "pro-photo" / "another-shot"
        self.receipt = self.archive / "receipt.json"
        self.adb.side_effect = self.run_adb
        code, _, err = self.cli(request_id="another-shot", project_root=alternative)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.read_receipt()["state"], "complete")

    def test_reconcile_without_any_pending_record_creates_no_state(self):
        code, _, err = self.reconcile("indoor-01")
        self.assertNotEqual(code, 0)
        self.assertIn("no local pending capture", err)
        self.assertFalse(self.state.exists())
        self.adb.assert_not_called()
        self.connect.assert_not_called()

    def test_pull_failure_never_repeats_shutter(self):
        self.media.collect_one_dng.side_effect = OSError(f"could not pull over {SERIAL}")
        code, out, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("Could not archive exactly one finalized new DNG", err)
        self.assertEqual(self.read_receipt()["state"], "collection_failed")
        self.assertNotIn(SERIAL, out + err + self.receipt.read_text(encoding="utf-8"))
        self.assertNotEqual(self.cli()[0], 0)
        self.assertTrue(self.pending.is_file())
        self.assertEqual(self.events, ["snapshot", "tap"])
        self.media.collect_one_dng.assert_called_once()

    def test_common_collection_problem_is_reported_without_paths_or_serials(self):
        self.media.collect_one_dng.side_effect = RuntimeError(
            f"Expected one new handset DNG but found 2 ({SERIAL}, /private-path)"
        )
        code, out, err = self.cli()
        self.assertNotEqual(code, 0)
        self.assertIn("More than one new handset DNG appeared", err)
        self.assertNotIn(SERIAL, out + err)
        self.assertNotIn("/private-path", out + err + self.receipt.read_text(encoding="utf-8"))

    def test_conversion_failure_retains_original_and_measured_metadata(self):
        with patch.object(photo, "write_green_tiff", side_effect=ValueError("failed conversion")):
            self.assertNotEqual(self.cli()[0], 0)
        self.assertEqual((self.archive / "new-frame.DNG").read_bytes(), self.original)
        receipt = self.read_receipt()
        self.assertEqual(receipt["state"], "conversion_failed")
        self.assertEqual(receipt["actual_exposure_s"], 1.5)
        self.assertEqual(receipt["actual_iso"], 800)
        self.assertFalse((self.archive / "green.tif").exists())
        self.assertNotEqual(self.cli()[0], 0)
        self.assertEqual(self.events, ["snapshot", "tap", "collect"])
        self.assertEqual(self.reconcile("indoor-01")[0], 0)
        self.assertEqual((self.archive / "new-frame.DNG").read_bytes(), self.original)
        self.assertEqual(self.read_receipt(), receipt)

    def test_invalid_request_id_and_exposure_fail_before_device_access(self):
        for request in ("", "../escape", r"..\escape", "NUL", "COM1.txt", "a:b", "trailing."):
            with self.subTest(request=request):
                self.assertNotEqual(self.cli(request_id=request)[0], 0)
        for exposure in ("0", "-1", "nan", "-inf", "inf"):
            with self.subTest(exposure=exposure):
                self.assertNotEqual(self.cli(exposure=exposure)[0], 0)
        self.adb.assert_not_called()
        self.connect.assert_not_called()
        self.assertFalse((self.root / "captures").exists())

    def test_packaged_capture_keeps_success_with_broken_stdout(self):
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("__init__.py", "adb.py", "dng.py", "pro_photo.py"):
            shutil.copyfile(SCRIPTS / name, scripts / name)
        help_result = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.pro_photo", "inspect", "--help"],
            cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--serial", help_result.stdout)
        fixture = """
from pathlib import Path
from types import SimpleNamespace
import hashlib
import sys
from scripts import pro_photo as photo

def fake_adb(*args, serial, timeout):
    if serial != 'attached-test-device':
        raise AssertionError('wrong serial')
    return 'device' if args == ('get-state',) else ''

def collect(before, *, archive_dir, **kwargs):
    payload = Path('reference.dng').read_bytes()
    path = archive_dir / 'original.dng'
    path.write_bytes(payload)
    return SimpleNamespace(path=path, size=len(payload), sha256=hashlib.sha256(payload).hexdigest())

photo.adb.run_adb = fake_adb
photo._capture_state_dir = lambda: Path('user-state')
photo._connect_device = lambda serial: SimpleNamespace(
    app_current=lambda: {'package': photo.CAMERA_PACKAGE},
    window_size=lambda: (1080, 2340),
    dump_hierarchy=lambda **kwargs: sys.argv[1],
)
photo._load_media = lambda: SimpleNamespace(
    DEFAULT_REMOTE_DIR='/sdcard/DCIM/Camera', dng_snapshot=lambda *args, **kwargs: set(),
    collect_one_dng=collect,
)
raise SystemExit(photo.main([
    'capture', '--serial', 'attached-test-device', '--request-id', 'indoor-01', '--exposure-s', '2',
]))
"""
        read_end, write_end = os.pipe()
        os.close(read_end)
        with os.fdopen(write_end, "wb") as broken_stdout:
            result = subprocess.run(
                [sys.executable, "-B", "-c", fixture, hierarchy(shutter())],
                cwd=self.root, stdout=broken_stdout, stderr=subprocess.PIPE, text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_receipt()["state"], "complete")


if __name__ == "__main__":
    unittest.main()
