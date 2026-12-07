import json
import subprocess
from pathlib import Path
import uiautomator2 as u2 # type: ignore

DATA_ROOT = Path(r"D:\photo backup\.astro\S25u-Capture-Data")
config_file = Path(__file__).resolve().parents[1] / "adb-client.json"
with config_file.open(encoding="utf-8-sig") as file:
    config = json.load(file)
ADB_PATH = config["adb_path"]
DEBUG_PORT = config["debug_port"]
DEVICE = f"{config['device_host']}:{DEBUG_PORT}"

def run_adb(*arguments: str, timeout: float = 10.0) -> str:
    command = [ADB_PATH, "-s", DEVICE, *arguments]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(f"ADB executable not found: {ADB_PATH}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ADB timed out after {timeout:g}s: {' '.join(arguments)}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        raise RuntimeError(f"ADB command failed: {detail or f'exit code {exc.returncode}'}") from exc

    return result.stdout.strip()

def tap(x: int, y: int) -> None:
    """Send a tap event to the device at the specified coordinates."""
    run_adb("shell", "input", "tap", str(x), str(y))

def camera_in_foreground() -> bool:
    output = run_adb("shell", "dumpsys", "window", "displays")
    on_phone_display = False

    for line in output.splitlines():
        line = line.strip()
        if line.startswith("Display: mDisplayId="):
            on_phone_display = line.split()[1] == "mDisplayId=0"
        elif on_phone_display and line.startswith("mCurrentFocus="):
            return " com.sec.android.app.camera/" in line

    return False

def open_camera() -> None:
    run_adb("shell", "am", "start", "-W", "-n", "com.sec.android.app.camera/.Camera")

def lock_screen_showing() -> bool:
    output = run_adb("shell", "dumpsys", "window", "policy")
    keyguard = output.partition("KeyguardServiceDelegate")[2]

    for line in keyguard.splitlines():
        flag = line.strip()
        if flag in ("showing=true", "showing=false"):
            return flag == "showing=true"

    raise RuntimeError("Could not read the lock-screen state")

def select_pro_photo() -> None:
    device = u2.connect(DEVICE)
    device.jsonrpc.setConfigurator({
        "waitForIdleTimeout": 0,
        "waitForSelectorTimeout": 0,
    })

    prefix = "com.sec.android.app.camera:id/"
    pro_controls = device(resourceId=prefix + "shooting_mode_pro_main")
    photo_shutter = device(resourceId=prefix + "center_button_container", descriptionMatches=r"(?i)^take(?: a)? picture$")

    slider = device(resourceId=prefix + "focus_slider")
    if photo_shutter.wait(timeout=1) and (pro_controls.wait(timeout=1) or slider.wait(timeout=1)):
        return

    device(
        resourceId=prefix + "shooting_mode_item_button_full",
        textMatches=r"(?i)^pro$",
        clickable=True,
    ).click(timeout=5)

    if not pro_controls.wait(timeout=5) or not photo_shutter.wait(timeout=5):
        raise RuntimeError("Samsung Camera did not switch to Pro Photo")

def select_lens(lens: str = "5x") -> None:
    descriptions = {
        "1x": "Wide-angle lens, Button",
        "5x": "Super telephoto lens, Button",
    }
    device = u2.connect(DEVICE)
    device.jsonrpc.setConfigurator({
        "waitForIdleTimeout": 0,
        "waitForSelectorTimeout": 0,
    })

    button = {
        "resourceId": "com.sec.android.app.camera:id/zoom_lens_text_button_main",
        "description": descriptions[lens],
    }
    selected = device(**button, selected=True)
    if selected.wait(timeout=1):
        return

    device(**button, clickable=True).click(timeout=5)
    if not selected.wait(timeout=5):
        raise RuntimeError(f"Camera did not select the {lens} lens")

def pro_photo_shutter() -> u2.UiObject:
    if not camera_in_foreground():
        raise RuntimeError("Open Samsung Camera first")

    device = u2.connect(DEVICE)
    device.jsonrpc.setConfigurator({
        "waitForIdleTimeout": 0,
        "waitForSelectorTimeout": 0,
    })

    prefix = "com.sec.android.app.camera:id/"
    pro_controls = device(resourceId=prefix + "shooting_mode_pro_main")
    focus_slider = device(resourceId=prefix + "focus_slider")
    if not (pro_controls.wait(timeout=1) or focus_slider.wait(timeout=1)):
        raise RuntimeError("Select Pro Photo first")

    return device(
        resourceId=prefix + "center_button_container",
        descriptionMatches=r"(?i)^take(?: a)? picture$",
        enabled=True,
        clickable=True,
    )