import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import imagecodecs
import numpy as np
import tifffile

from dng import write_green_tiff


DNG_VERSION = (50706, "B", 4, b"\x01\x06\x00\x00", False)
ORIENTATION = (274, "H", 1, 6, False)


class WriteGreenTiffTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.destination = self.root / "green.TIFF"

    def make_input(
        self, name="input.dng", *, is_dng=True,
        photometric=tifffile.PHOTOMETRIC.LINEAR_RAW,
    ) -> Path:
        path = self.root / name
        pixels = np.array([
            [[257, 0, 98], [1234, 1, 4000]],
            [[777, 4095, 321], [20, 500, 44]],
            [[3, 1024, 90], [97, 7, 17]],
        ], dtype=np.uint16)
        # TIFF packs each row of 12-bit samples from its most significant bit.
        strips = (
            np.packbits((row.reshape(-1, 1) >> np.arange(11, -1, -1)) & 1).tobytes()
            for row in pixels
        )
        tags = [ORIENTATION]
        if is_dng:
            tags.append(DNG_VERSION)
        tifffile.imwrite(
            path, strips, shape=pixels.shape, dtype=pixels.dtype,
            photometric=photometric, planarconfig="contig", bitspersample=12,
            rowsperstrip=1, metadata=None, extratags=tags,
        )
        return path

    def test_writes_full_native_green_as_uncompressed_uint16(self) -> None:
        source = self.make_input()
        original = source.read_bytes()

        result = write_green_tiff(str(source), str(self.destination))

        self.assertEqual(result, self.destination)
        self.assertEqual(source.read_bytes(), original)
        with tifffile.TiffFile(result) as output:
            self.assertEqual(len(output.pages), 1)
            page = output.pages[0]
            self.assertEqual(page.axes, "YX")
            self.assertEqual(page.dtype, np.dtype(np.uint16))
            self.assertEqual(page.bitspersample, 16)
            self.assertEqual(page.samplesperpixel, 1)
            self.assertEqual(page.photometric, tifffile.PHOTOMETRIC.MINISBLACK)
            self.assertEqual(page.compression, tifffile.COMPRESSION.NONE)
            self.assertIsNone(page.tags.get("Orientation"))
            np.testing.assert_array_equal(
                page.asarray(), [[0, 16], [65520, 8000], [16384, 112]],
            )

    def test_rejects_incompatible_tiffs(self) -> None:
        untagged = self.make_input("untagged.dng", is_dng=False)
        rgb = self.make_input("rgb.dng", photometric=tifffile.PHOTOMETRIC.RGB)
        sixteen_bit = self.root / "sixteen-bit.dng"
        tifffile.imwrite(
            sixteen_bit, np.zeros((3, 2, 3), dtype=np.uint16),
            photometric=tifffile.PHOTOMETRIC.LINEAR_RAW, planarconfig="contig",
            extratags=[DNG_VERSION], metadata=None,
        )
        for source in (untagged, rgb, sixteen_bit):
            with self.subTest(source=source.name):
                with self.assertRaisesRegex(ValueError, "DNGVersion|12-bit RGB LinearRaw"):
                    write_green_tiff(source, self.destination)
                self.assertFalse(self.destination.exists())

    def test_rejects_out_of_range_sample_despite_12_bit_tag(self) -> None:
        source = self.root / "mislabeled.dng"
        pixels = np.full((4, 6, 3), (1234, 50000, 4095), dtype=np.uint16)
        jpeg = imagecodecs.jpeg_encode(
            pixels, bitspersample=16, lossless=True, colorspace="RGB",
            outcolorspace="RGB",
        )
        tifffile.imwrite(
            source, iter([jpeg]), shape=pixels.shape, dtype=pixels.dtype,
            bitspersample=12, compression="jpeg",
            photometric=tifffile.PHOTOMETRIC.LINEAR_RAW, planarconfig="contig",
            extratags=[DNG_VERSION], metadata=None,
        )
        with self.assertRaisesRegex(ValueError, "outside the 12-bit range"):
            write_green_tiff(source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_rejects_wrong_destination_suffix(self) -> None:
        source = self.make_input()
        wrong = self.root / "green.png"
        with self.assertRaisesRegex(ValueError, r"\.tif or \.tiff"):
            write_green_tiff(source, wrong)
        self.assertFalse(wrong.exists())

    def test_refuses_existing_destination_and_source_path(self) -> None:
        source = self.make_input("input.tif")
        self.destination.write_bytes(b"existing")
        for path in (self.destination, source):
            with self.subTest(path=path.name):
                original = path.read_bytes()
                with self.assertRaises(FileExistsError):
                    write_green_tiff(source, path)
                self.assertEqual(path.read_bytes(), original)

    def test_decode_failure_leaves_no_output(self) -> None:
        source = self.make_input()
        with patch.object(tifffile.TiffPage, "asarray", side_effect=OSError("decode failed")):
            with self.assertRaisesRegex(OSError, "decode failed"):
                write_green_tiff(source, self.destination)
        self.assertFalse(self.destination.exists())

    def test_write_failure_removes_partial_output_and_allows_retry(self) -> None:
        source = self.make_input()

        def fail_after_write(output, *args, **kwargs):
            output.write(b"partial TIFF")
            raise OSError("write failed")

        with patch.object(tifffile, "imwrite", side_effect=fail_after_write):
            with self.assertRaisesRegex(OSError, "write failed"):
                write_green_tiff(source, self.destination)
        self.assertFalse(self.destination.exists())
        self.assertEqual(write_green_tiff(source, self.destination), self.destination)
