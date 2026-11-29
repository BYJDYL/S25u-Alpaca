import unittest
from unittest.mock import patch

import adb


class RunAdbSerialTests(unittest.TestCase):
    @patch.object(adb.subprocess, "run")
    def test_model_query_uses_trimmed_wireless_serial(self, run) -> None:
        original_device = adb.DEVICE
        run.return_value.stdout = "SM-S938B\r\n"

        model = adb.run_adb(
            "shell", "getprop", "ro.product.model",
            serial=" \t192.0.2.10:5555 \n",
            timeout=3.0,
        )

        self.assertEqual(model, "SM-S938B")
        self.assertEqual(adb.DEVICE, original_device)
        run.assert_called_once_with(
            [adb.ADB_PATH, "-s", "192.0.2.10:5555", "shell", "getprop", "ro.product.model"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=3.0,
        )

    @patch.object(adb.subprocess, "run")
    def test_omitted_and_none_use_current_default(self, run) -> None:
        run.return_value.stdout = "device\r\n"

        for current_device, options in (
            ("192.0.2.20:5555", {}),
            ("192.0.2.21:5555", {"serial": None}),
        ):
            with self.subTest(options=options), patch.object(adb, "DEVICE", current_device):
                adb.run_adb("get-state", **options)
                self.assertEqual(
                    run.call_args.args[0], [adb.ADB_PATH, "-s", current_device, "get-state"]
                )
                self.assertEqual(run.call_args.kwargs["timeout"], 10.0)

    @patch.object(adb.subprocess, "run")
    def test_blank_serial_fails_before_subprocess(self, run) -> None:
        for serial in ("", " \t\n"):
            with self.subTest(serial=serial), self.assertRaises(ValueError):
                adb.run_adb("get-state", serial=serial)

        run.assert_not_called()
