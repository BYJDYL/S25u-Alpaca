# S25u-Alpaca

The Windows project uses this checkout as a Python package named `scripts`. From its parent directory, the archived replay reads one Samsung 12-bit RGB LinearRaw DNG and publishes a full-frame 16-bit green-channel TIFF to NINA File Camera.

Use Python 3.12 and install `scripts/requirements-replay.txt` in the interpreter that will run the replay. Create sibling `staging` and `nina-inbox` folders on the same volume. Configure NINA File Camera to watch `nina-inbox` with the TIFF filter and **Always listen to file changes** enabled. Set Bayer and bulb modes off and connect File Camera.

In Advanced Sequencer, add **External Script** followed by a single **Take Exposure**. The external command calls PowerShell with the script and input paths on your machine, for example:

```text
"C:\Program Files\PowerShell\7\pwsh.exe" -NoProfile -NonInteractive -File "D:\your-project\scripts\run_replay.ps1" -SourceDng "D:\your-photos\frame.dng" -Python "D:\your-project\.venv\Scripts\python.exe"
```

Use one attempt and **Abort on Error**. One second is sufficient for the File Camera read. The phone's actual exposure time is in the original DNG. A claim in `staging` prevents a second publication of the same basename, even after the TIFF leaves the inbox. If a publish fails, inspect the claim, staged image and destination before rearming it.

## Stock Pro Photo stills

Install `requirements-capture.txt` in Python 3.12 and point `ADB_PATH` in `adb.py` at your Windows ADB executable. Connect the S25 over wireless ADB. On the phone, choose **Pro** photo mode, the 1× lens and RAW output. Set ISO, focus and shutter speed by hand.

From the project directory containing `scripts`, run the supervised helper. The example uses a shutter time of one second.

```powershell
& .\scripts\run_pro_photo.ps1 -Python ".\.venv\Scripts\python.exe" -ExposureSeconds 1
```

The helper inspects the active Samsung controls and checks the phone's camera folder. Type `SHOOT` at its prompt to request one still. Pass `-InspectOnly` to do the inspection alone. An explicit `-Serial` selects an already attached ADB transport. Automatic selection requires exactly one connected wireless Galaxy S25 Ultra matching this rig.

The equivalent Python entry points are:

```text
python -m scripts.pro_photo inspect --serial SERIAL
python -m scripts.pro_photo capture --serial SERIAL --request-id indoor-001 --exposure-s 1
```

Each intentional shot has its own request ID. The default phone directory is `/sdcard/DCIM/Camera`, including its immediate `RAW` subdirectory. The original DNG, its derived `green.tif` and `receipt.json` are archived under `captures/pro-photo/<request-id>/`. The receipt records the expected exposure separately from actual exposure and ISO in the DNG. The command issues one tap. A missing, changing or ambiguous source ends the attempt.

If a command loses contact after issuing the shutter, check the phone, request receipt and any partial transfer before clearing the pending shot. After accounting for it, run `python -m scripts.pro_photo reconcile --request-id EXACT_ID --confirm-accounted`. Reconciliation performs local bookkeeping. It preserves the original receipt and archive, and the used request ID stays reserved.
