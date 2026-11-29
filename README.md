# S25u-Alpaca

The Windows project uses this checkout as a Python package named `scripts`. From its parent directory, the archived replay reads one Samsung 12-bit RGB LinearRaw DNG and publishes a full-frame 16-bit green-channel TIFF to NINA File Camera.

Use Python 3.12 and install `scripts/requirements-replay.txt` in the interpreter that will run the replay. Create sibling `staging` and `nina-inbox` folders on the same volume. Configure NINA File Camera to watch `nina-inbox` with the TIFF filter and **Always listen to file changes** enabled. Set Bayer and bulb modes off and connect File Camera.

In Advanced Sequencer, add **External Script** followed by a single **Take Exposure**. The external command calls PowerShell with the script and input paths on your machine, for example:

```text
"C:\Program Files\PowerShell\7\pwsh.exe" -NoProfile -NonInteractive -File "D:\your-project\scripts\run_replay.ps1" -SourceDng "D:\your-photos\frame.dng" -Python "D:\your-project\.venv\Scripts\python.exe"
```

Use one attempt and **Abort on Error**. One second is sufficient for the File Camera read. The phone's actual exposure time is in the original DNG. A claim in `staging` prevents a second publication of the same basename, even after the TIFF leaves the inbox. If a publish fails, inspect the claim, staged image and destination before rearming it.
