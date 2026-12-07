from . import adb, focus, server
import subprocess
from pathlib import Path
import time

def main() -> None:
    subprocess.run([adb.ADB_PATH, "connect", adb.DEVICE], check=True)
    state = adb.run_adb("get-state")

    if state != "device":
        raise RuntimeError(f"Unexpected ADB connection state: {state!r}")

    if adb.lock_screen_showing():
        print("Unlock the phone to continue.")
        while adb.lock_screen_showing():
            time.sleep(1)

    if not adb.camera_in_foreground():
        adb.open_camera()
        if not adb.camera_in_foreground():
            raise RuntimeError("Samsung Camera did not come to the foreground.")

    scrcpy_path = Path(adb.ADB_PATH).with_name("scrcpy.exe")
    subprocess.Popen([str(scrcpy_path), "-s", adb.DEVICE, "--no-audio", "--turn-screen-off"], cwd=scrcpy_path.parent)

    print(f"Connected; {adb.DEVICE}")
    print("Model:", adb.run_adb("shell", "getprop", "ro.product.model"))
    print("Display:", adb.run_adb("shell", "wm", "size"))

    adb.select_pro_photo()
    device = adb.u2.connect(adb.DEVICE)
    device.jsonrpc.setConfigurator({
        "waitForIdleTimeout": 0,
        "waitForSelectorTimeout": 0,
    })
    if not focus.focus_slider_open(device):
        adb.select_lens("5x")
    focus.open_focus_slider(device)

    controller = focus.FocusController()
    controller.home_zero()
    controller.move_to(100)
    server.serve(controller)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        raise SystemExit(str(exc))