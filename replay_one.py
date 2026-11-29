import os
import sys
from pathlib import Path

from .dng import write_green_tiff

def replay_one(source: str | Path, project_root: str | Path) -> Path:
    source = Path(source)
    project_root = Path(project_root)
    name = source.with_suffix(".tif").name
    staging = project_root / "staging"
    staged = staging / name
    destination = project_root / "nina-inbox" / name
    claim = staging / f"{source.name}.claim"
    claim.touch(exist_ok=False)
    try:
        write_green_tiff(source, staged)
    except BaseException:
        claim.unlink()
        raise
    os.rename(staged, destination)
    return destination

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Use python -B -m scripts.replay_one <source.dng>")
    try:
        replay_one(sys.argv[1], Path(__file__).resolve().parent.parent)
    except Exception as error:
        raise SystemExit(f"Replay failed ({error})") from None
