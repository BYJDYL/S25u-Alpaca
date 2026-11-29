import hashlib
import shlex
import sys
import unittest
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(SCRIPTS.parent), *sys.path]):
    media = import_module(f"{SCRIPTS.name}.still_media")


SERIAL = "192.0.2.37:5555"
CAMERA = "/sdcard/DCIM/Camera"
NEW_DNG = CAMERA + "/new frame.dng"
OLD_DNG = CAMERA + "/old.dng"
CONTENTS = b"recorded RAW bytes"


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, delay: float) -> None:
        self.now += delay


@dataclass(frozen=True)
class HandsetFile:
    data: bytes = CONTENTS
    modified: str = "2026-11-29 01:02:03.000000000 +1300"
    inode: int = 1000


class FakeAdb:
    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.files = {}
        self.files_at = lambda now: self.files
        self.calls = []
        self.pulls = []
        self.copy_dng = lambda source, target, data: target.write_bytes(data)
        self.listing_override = None

    def run(self, *args: str, serial: str, timeout: float) -> str:
        self.calls.append((args, serial, timeout))
        if serial != SERIAL or timeout <= 0:
            raise AssertionError(f"Invalid ADB routing ({serial!r}, {timeout})")

        files = self.files_at(self.clock.now)
        if len(args) == 3 and args[0] == "pull":
            _, source, target = args
            target = Path(target)
            self.pulls.append((self.clock.now, source, target))
            self.copy_dng(source, target, files[source].data)
            return "1 file pulled"

        if len(args) != 3 or args[:2] != ("shell", "-T"):
            raise AssertionError(f"Unexpected ADB operation {args!r}")
        command = shlex.split(args[2])
        if command[:2] == ["toybox", "find"]:
            expected = shlex.split(
                r"-mindepth 1 -maxdepth 2 \( -type d ! -iname RAW -prune \) "
                r"-o \( -type f -iname '*.dng' -print0 \)"
            )
            if command[3:] != expected:
                raise AssertionError(f"Unexpected find arguments {command!r}")
            prefix = command[2] + "/"
            if self.listing_override is not None:
                return self.listing_override
            names = []
            for path in files:
                if not path.startswith(prefix) or not path.lower().endswith(".dng"):
                    continue
                parents = path[len(prefix):].lower().split("/")[:-1]
                if parents in ([], ["raw"]):
                    names.append(path)
            return "".join(name + "\0" for name in names)

        if command[:4] == ["toybox", "stat", "-c", "%s %i %y"] and len(command) == 5:
            item = files[command[4]]
            return f"{len(item.data)} {item.inode} {item.modified}"

        if command[:3] == ["toybox", "sha256sum", "<"] and len(command) == 4:
            return hashlib.sha256(files[command[3]].data).hexdigest() + "  -"

        raise AssertionError(f"Unexpected ADB shell command {command!r}")


class StillMediaTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.archive = Path(folder.name) / "attempt archive"
        self.clock = Clock()
        self.adb = FakeAdb(self.clock)
        self.enterContext(patch.object(media, "time", self.clock))
        self.enterContext(patch.object(media.adb, "run_adb", self.adb.run))

    def collect(self, before=None, *, exposure=0.1, remote_dir=CAMERA):
        return media.collect_one_dng(
            before if before is not None else set(), serial=SERIAL,
            archive_dir=self.archive, exposure_s=exposure, remote_dir=remote_dir,
        )

    def assert_isolated_copy(self, bytes_expected: bytes) -> None:
        self.assertEqual(list(self.archive.glob("*.dng")), [])
        retained, = self.archive.glob(".dng-pull-*/payload.part")
        self.assertEqual(retained.read_bytes(), bytes_expected)
        self.assertEqual(len(self.adb.pulls), 1)

    def test_scoped_snapshot_and_copy_support_spaces_apostrophes_and_explicit_serial(self) -> None:
        self.assertEqual(media.DEFAULT_REMOTE_DIR, CAMERA)
        remote_dir = "/sdcard/DCIM/Camera club's nights"
        old = remote_dir + "/an old photo.dng"
        new = remote_dir + "/rAw/first night's frame.DNG"
        self.adb.files.update({
            old: HandsetFile(),
            remote_dir + "/burst/unrelated.dng": HandsetFile(),
            remote_dir + "/RAW/deeper/unrelated.dng": HandsetFile(),
            CAMERA + "/different folder.dng": HandsetFile(),
        })
        before = media.dng_snapshot(SERIAL, remote_dir)
        self.assertEqual(before, {old})
        self.adb.files.update({
            new: HandsetFile(),
            remote_dir + "/first night's frame.jpg": HandsetFile(),
        })

        result = self.collect(before, remote_dir=remote_dir)

        target = self.archive / "first night's frame.DNG"
        self.assertEqual(result, media.PulledDng(
            target, new, len(CONTENTS), hashlib.sha256(CONTENTS).hexdigest(),
        ))
        self.assertEqual(list(self.archive.iterdir()), [target])
        self.assertEqual(target.read_bytes(), CONTENTS)
        self.assertEqual(self.adb.files[new].data, CONTENTS)
        (_, pulled, scratch), = self.adb.pulls
        self.assertEqual(pulled, new)
        self.assertEqual(scratch.parent.parent, self.archive)

    def test_delayed_then_growing_dng_waits_for_finished_nonzero_bytes(self) -> None:
        started = self.clock.now

        def files_at(now):
            elapsed = now - started
            if elapsed < 12:
                return {OLD_DNG: HandsetFile()}
            if elapsed < 14:
                candidate = HandsetFile(b"")
            elif elapsed < 22:
                candidate = HandsetFile(b"a" * (int(elapsed) - 13))
            else:
                candidate = HandsetFile()
            return {OLD_DNG: HandsetFile(), NEW_DNG: candidate}

        self.adb.files_at = files_at
        result = self.collect({OLD_DNG}, exposure=1.0)

        self.assertEqual(result.path.read_bytes(), CONTENTS)
        self.assertGreaterEqual(self.adb.pulls[0][0], started + 24)
        self.assertEqual(len(self.adb.pulls), 1)

    def test_long_exposure_and_same_size_write_require_current_mtime_quiet_window(self) -> None:
        started = self.clock.now
        initial = HandsetFile(b"\0" * len(CONTENTS))
        finished = HandsetFile(modified="2026-11-29 01:02:30.123456789 +1300")

        def files_at(now):
            elapsed = now - started
            if elapsed < 0.5:
                return {}
            return {NEW_DNG: initial if elapsed < 25.5 else finished}

        self.adb.files_at = files_at
        result = self.collect(exposure=24.0)

        self.assertEqual(result.path.read_bytes(), CONTENTS)
        self.assertGreaterEqual(self.adb.pulls[0][0], started + 27.5)
        self.assertEqual(len(self.adb.pulls), 1)

    def test_missing_or_empty_dng_times_out(self) -> None:
        for files, message in (({}, "new DNG"), ({NEW_DNG: HandsetFile(b"")}, "finish writing")):
            with self.subTest(files=files):
                start = self.clock.now
                self.adb.files = files
                with self.assertRaisesRegex(TimeoutError, message):
                    self.collect(exposure=3.0)
                self.assertGreater(self.clock.now, start + 3)
                self.assertLess(self.clock.now, start + 40)
        self.assertFalse(self.archive.exists())
        self.assertEqual(self.adb.pulls, [])

    def test_multiple_new_dngs_are_ambiguous(self) -> None:
        self.adb.files = {
            OLD_DNG: HandsetFile(),
            NEW_DNG: HandsetFile(),
            CAMERA + "/RAW/another.DNG": HandsetFile(),
            CAMERA + "/new frame.jpg": HandsetFile(),
        }
        with self.assertRaisesRegex(RuntimeError, "one new handset DNG but found 2"):
            self.collect({OLD_DNG})
        self.assertEqual(self.adb.pulls, [])
        self.assertFalse(self.archive.exists())

    def test_second_file_during_pull_blocks_publication(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()

        def copy(source, target, data):
            target.write_bytes(data)
            self.adb.files[CAMERA + "/RAW/extra.dng"] = HandsetFile()

        self.adb.copy_dng = copy
        with self.assertRaisesRegex(RuntimeError, "one new handset DNG but found 2"):
            self.collect()
        self.assert_isolated_copy(CONTENTS)

    def test_second_file_during_final_stat_blocks_publication(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()
        stats_after_pull = 0

        def run(*args, **kwargs):
            nonlocal stats_after_pull
            output = self.adb.run(*args, **kwargs)
            if self.adb.pulls and args[2].startswith("toybox stat "):
                stats_after_pull += 1
                if stats_after_pull == 2:
                    self.adb.files[CAMERA + "/RAW/late.dng"] = HandsetFile()
            return output

        with (
            patch.object(media.adb, "run_adb", run),
            self.assertRaisesRegex(RuntimeError, "one new handset DNG but found 2"),
        ):
            self.collect()
        self.assert_isolated_copy(CONTENTS)

    def test_replacement_during_pull_blocks_publication(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()

        def copy(source, target, data):
            target.write_bytes(data)
            self.adb.files[CAMERA + "/replacement.dng"] = self.adb.files.pop(source)

        self.adb.copy_dng = copy
        with self.assertRaisesRegex(RuntimeError, "changed or disappeared"):
            self.collect()
        self.assert_isolated_copy(CONTENTS)

    def test_remote_metadata_changes_during_pull_block_publication(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()

        def copy(source, target, data):
            target.write_bytes(data)
            self.adb.files[source] = HandsetFile(modified="2026-11-29 01:02:03.000000001 +1300")

        self.adb.copy_dng = copy
        with self.assertRaisesRegex(RuntimeError, "metadata changed"):
            self.collect()
        self.assert_isolated_copy(CONTENTS)

    def test_remote_content_changes_with_identical_stat_block_publication(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()

        def copy(source, target, data):
            target.write_bytes(data)
            self.adb.files[source] = HandsetFile(data.upper())

        self.adb.copy_dng = copy
        with self.assertRaisesRegex(RuntimeError, "Handset DNG SHA-256 changed"):
            self.collect()
        self.assert_isolated_copy(CONTENTS)

    def test_short_or_corrupt_transfers_are_kept_separate(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()
        original_archive = self.archive
        for relative, copied, message in (
            ("short", CONTENTS[:-1], "bytes but the handset reported"),
            ("corrupt", CONTENTS.upper(), "SHA-256 does not match"),
        ):
            with self.subTest(relative=relative):
                self.archive = original_archive / relative
                self.adb.pulls.clear()
                self.adb.copy_dng = lambda source, target, data: target.write_bytes(copied)
                with self.assertRaisesRegex(RuntimeError, message):
                    self.collect()
                self.assert_isolated_copy(copied)

    def test_missing_transfer_is_reported(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()
        self.adb.copy_dng = lambda source, target, data: None
        with self.assertRaisesRegex(RuntimeError, "did not create the temporary DNG"):
            self.collect()
        self.assertEqual(list(self.archive.iterdir()), [])
        self.assertEqual(len(self.adb.pulls), 1)

    def test_disk_failure_keeps_partial_copy_without_retry(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()

        def copy(source, target, data):
            target.write_bytes(data[:3])
            raise RuntimeError("ADB command failed (No space left on device)")

        self.adb.copy_dng = copy
        with self.assertRaisesRegex(RuntimeError, "No space left on device"):
            self.collect()
        self.assert_isolated_copy(CONTENTS[:3])

    def test_existing_archive_is_preserved_without_a_pull(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()
        self.archive.mkdir()
        target = self.archive / "new frame.dng"
        target.write_bytes(b"already archived")
        with self.assertRaisesRegex(FileExistsError, "archive already exists"):
            self.collect()
        self.assertEqual(target.read_bytes(), b"already archived")
        self.assertEqual(self.adb.pulls, [])

    def test_archive_collision_after_pull_keeps_both_copies(self) -> None:
        self.adb.files[NEW_DNG] = HandsetFile()
        destination = self.archive / "new frame.dng"

        def copy(source, target, data):
            target.write_bytes(data)
            destination.write_bytes(b"racing archive")

        self.adb.copy_dng = copy
        with self.assertRaisesRegex(FileExistsError, "archive already exists"):
            self.collect()
        self.assertEqual(destination.read_bytes(), b"racing archive")
        retained, = self.archive.glob(".dng-pull-*/payload.part")
        self.assertEqual(retained.read_bytes(), CONTENTS)
        self.assertEqual(len(self.adb.pulls), 1)

    def test_unsafe_sources_and_invalid_exposures_fail_before_adb(self) -> None:
        for remote_dir in (
            None, "/sdcard/DCIM", "/sdcard/DCIM/", "/sdcard/DCIM//Camera",
            "/sdcard/DCIM/../Camera", "/sdcard/DCIM/Camera\nnext", "/sdcard/Pictures",
        ):
            with self.subTest(remote_dir=remote_dir), self.assertRaises(ValueError):
                media.dng_snapshot(SERIAL, remote_dir)
        for serial in (None, "", " \t "):
            with self.subTest(serial=serial), self.assertRaises(ValueError):
                media.dng_snapshot(serial)
        for exposure in (0, -1, float("inf"), float("nan")):
            with self.subTest(exposure=exposure), self.assertRaises(ValueError):
                self.collect(exposure=exposure)
        self.assertEqual(self.adb.calls, [])

    def test_invalid_windows_leaf_never_pulls(self) -> None:
        for name in ("CON.dng", "COM1.DNG", "file:stream.dng", "frame?.dng"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(ValueError, "unsafe for the Windows archive"),
            ):
                self.adb.files = {CAMERA + "/" + name: HandsetFile()}
                self.collect()
        self.assertEqual(self.adb.pulls, [])
        self.assertFalse(self.archive.exists())

    def test_malformed_listing_fails_closed(self) -> None:
        for output in (NEW_DNG, NEW_DNG + "\0\0", "/sdcard/DCIM/Other/wrong.dng\0"):
            with self.subTest(output=output), self.assertRaises(RuntimeError):
                self.adb.listing_override = output
                media.dng_snapshot(SERIAL)
