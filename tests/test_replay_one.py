import os
import shutil
import subprocess
import sys
import unittest
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
import tifffile


SCRIPTS = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(SCRIPTS.parent), *sys.path]):
    replay = import_module(f"{SCRIPTS.name}.replay_one")


class ReplayOneTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.inbox = self.root / "nina-inbox"
        self.staging = self.root / "staging"
        self.inbox.mkdir()
        self.staging.mkdir()
        self.source = self.root / "indoor frame.dng"
        self.destination = self.inbox / "indoor frame.tif"
        self.staged = self.staging / "indoor frame.tif"
        self.claim = self.staging / "indoor frame.dng.claim"

        pixels = np.array([
            [[257, 0, 98], [1234, 1, 4000]],
            [[777, 4095, 321], [20, 500, 44]],
        ], dtype=np.uint16)
        strips = (
            np.packbits((row.reshape(-1, 1) >> np.arange(11, -1, -1)) & 1).tobytes()
            for row in pixels
        )
        tifffile.imwrite(
            self.source, strips, shape=pixels.shape, dtype=pixels.dtype,
            photometric=tifffile.PHOTOMETRIC.LINEAR_RAW, planarconfig="contig",
            bitspersample=12, rowsperstrip=1, metadata=None,
            extratags=[(50706, "B", 4, b"\x01\x06\x00\x00", False)],
        )
        self.original = self.source.read_bytes()

    def test_publishes_one_finished_and_closed_tiff_from_staging(self) -> None:
        imwrite = tifffile.imwrite
        rename = os.rename
        outputs = []

        def write_in_staging(output, *args, **kwargs):
            self.assertEqual(Path(output.name), self.staged)
            self.assertTrue(self.claim.is_file())
            self.assertEqual(list(self.inbox.iterdir()), [])
            outputs.append(output)
            return imwrite(output, *args, **kwargs)

        def rename_closed(staged, destination):
            self.assertEqual((staged, destination), (self.staged, self.destination))
            self.assertEqual(list(self.inbox.iterdir()), [])
            self.assertEqual(len(outputs), 1)
            self.assertTrue(outputs[0].closed)
            return rename(staged, destination)

        with (
            patch.object(tifffile, "imwrite", side_effect=write_in_staging),
            patch.object(os, "rename", side_effect=rename_closed) as publish,
        ):
            result = replay.replay_one(str(self.source), str(self.root))

        publish.assert_called_once()
        self.assertEqual(result, self.destination)
        self.assertEqual(list(self.inbox.iterdir()), [self.destination])
        image = tifffile.imread(result)
        self.assertEqual(image.dtype, np.dtype(np.uint16))
        np.testing.assert_array_equal(image, [[0, 16], [65520, 8000]])
        self.assertEqual(list(self.staging.iterdir()), [self.claim])
        self.assertEqual(self.source.read_bytes(), self.original)

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows rename semantics")
    def test_retries_preserve_existing_destination(self) -> None:
        result = replay.replay_one(self.source, self.root)
        published = result.read_bytes()
        with self.assertRaises(FileExistsError):
            replay.replay_one(self.source, self.root)
        self.assertEqual(result.read_bytes(), published)
        self.assertEqual(list(self.inbox.iterdir()), [self.destination])
        self.assertEqual(list(self.staging.iterdir()), [self.claim])
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_claim_blocks_replay_after_consumer_moves_tiff(self) -> None:
        result = replay.replay_one(self.source, self.root)
        published = result.read_bytes()
        consumed = result.rename(self.root / "consumed.tif")
        other_archive = self.root / "other-archive"
        other_archive.mkdir()
        same_basename = other_archive / self.source.name
        shutil.copyfile(self.source, same_basename)

        for source in (self.source, same_basename):
            with self.subTest(source=source):
                with self.assertRaises(FileExistsError):
                    replay.replay_one(source, self.root)
                self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertEqual(consumed.read_bytes(), published)
        self.assertEqual(list(self.staging.iterdir()), [self.claim])

        another_replay = self.source.with_name("later frame.dng")
        shutil.copyfile(self.source, another_replay)
        next_image = replay.replay_one(another_replay, self.root)
        self.assertEqual(next_image, self.inbox / "later frame.tif")
        self.assertEqual(list(self.inbox.iterdir()), [next_image])

    @unittest.skipUnless(sys.platform == "win32", "Requires Windows rename semantics")
    def test_destination_created_during_conversion_is_preserved(self) -> None:
        convert = replay.write_green_tiff

        def convert_with_collision(source, staged):
            result = convert(source, staged)
            self.destination.write_bytes(b"other publisher's output")
            return result

        with patch.object(replay, "write_green_tiff", side_effect=convert_with_collision):
            with self.assertRaises(FileExistsError):
                replay.replay_one(self.source, self.root)
        self.assertEqual(self.destination.read_bytes(), b"other publisher's output")
        self.assertEqual(list(self.inbox.iterdir()), [self.destination])
        self.assertEqual(set(self.staging.iterdir()), {self.claim, self.staged})
        np.testing.assert_array_equal(tifffile.imread(self.staged), [[0, 16], [65520, 8000]])

    def test_uncertain_rename_keeps_claim_after_consumer_moves_tiff(self) -> None:
        rename = os.rename

        def lose_rename_result(staged, destination):
            rename(staged, destination)
            raise OSError("rename result lost")

        with patch.object(os, "rename", side_effect=lose_rename_result):
            with self.assertRaisesRegex(OSError, "rename result lost"):
                replay.replay_one(self.source, self.root)
        self.destination.rename(self.root / "consumed.tif")
        with self.assertRaises(FileExistsError):
            replay.replay_one(self.source, self.root)
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertEqual(list(self.staging.iterdir()), [self.claim])

    def test_existing_staged_file_is_preserved(self) -> None:
        self.staged.write_bytes(b"existing staging file")
        with self.assertRaises(FileExistsError):
            replay.replay_one(self.source, self.root)
        self.assertEqual(self.staged.read_bytes(), b"existing staging file")
        self.assertEqual(list(self.staging.iterdir()), [self.staged])
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_conversion_failure_removes_scratch_and_allows_retry(self) -> None:
        unrelated = self.staging / "existing.txt"
        unrelated.write_bytes(b"another staging file")

        def fail_write(output, *args, **kwargs):
            output.write(b"partial TIFF")
            raise OSError("conversion failed")

        with patch.object(tifffile, "imwrite", side_effect=fail_write):
            with self.assertRaisesRegex(OSError, "conversion failed"):
                replay.replay_one(self.source, self.root)
        self.assertEqual(list(self.inbox.iterdir()), [])
        self.assertEqual(list(self.staging.iterdir()), [unrelated])
        self.assertEqual(unrelated.read_bytes(), b"another staging file")
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(replay.replay_one(self.source, self.root), self.destination)

    def test_success_does_not_depend_on_staging_cleanup(self) -> None:
        error = PermissionError("staging cleanup failed")
        with (
            patch.object(TemporaryDirectory, "cleanup", side_effect=error),
            patch.object(Path, "unlink", side_effect=error),
        ):
            self.assertEqual(replay.replay_one(self.source, self.root), self.destination)
        self.assertEqual(list(self.inbox.iterdir()), [self.destination])
        self.assertEqual(list(self.staging.iterdir()), [self.claim])

    def packaged_cli(self) -> list[str]:
        scripts = self.root / "scripts"
        scripts.mkdir()
        for name in ("__init__.py", "dng.py", "replay_one.py"):
            shutil.copyfile(SCRIPTS / name, scripts / name)
        return [sys.executable, "-B", "-m", "scripts.replay_one"]

    def test_packaged_cli(self) -> None:
        (self.root / "invalid.dng").write_bytes(b"not a DNG")
        command = self.packaged_cli()

        for args in ([], [self.source.name] * 2, ["missing.dng"], ["invalid.dng"]):
            with self.subTest(args=args):
                result = subprocess.run(
                    [*command, *args], cwd=self.root, capture_output=True, text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr)
                self.assertEqual(list(self.inbox.iterdir()), [])
                self.assertEqual(list(self.staging.iterdir()), [])

        result = subprocess.run(
            [*command, self.source.name], cwd=self.root, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.inbox.iterdir()), [self.destination])
        np.testing.assert_array_equal(tifffile.imread(self.destination), [[0, 16], [65520, 8000]])
        self.assertEqual(list(self.staging.iterdir()), [self.claim])
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_packaged_cli_succeeds_with_broken_stdout(self) -> None:
        command = [*self.packaged_cli(), self.source.name]
        read_end, write_end = os.pipe()
        os.close(read_end)
        with os.fdopen(write_end, "wb") as broken_stdout:
            result = subprocess.run(
                command, cwd=self.root, stdout=broken_stdout, stderr=subprocess.PIPE, text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.inbox.iterdir()), [self.destination])
        self.assertEqual(list(self.staging.iterdir()), [self.claim])
