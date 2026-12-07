import time
from . import adb

FOCUS_Y = 2360
CENTER_X = 720
LEFT_EDGE_X = 304
RIGHT_EDGE_X = 1138

PIXELS_PER_HALF_STEP = 16
MAX_TAP_STEPS = 26 # 0.13 focus movement
HOME_TAPS = 8
TAP_DELAY_S = 0.4


def focus_display(device) -> dict[str, int]:
    native = device.adb_device
    rotation = native.rotation()
    width, height = native.window_size(landscape=rotation % 2 == 1)
    return {
        "displayRotation": rotation,
        "displayWidth": width,
        "displayHeight": height,
    }

def focus_point(x: int, display: dict[str, int]) -> tuple[int, int]:
    rotation = display["displayRotation"]
    width = display["displayWidth"]
    height = display["displayHeight"]

    if rotation == 1:
        return FOCUS_Y, height - 1 -x
    if rotation == 2:
        return width - 1 - x, height - 1 - FOCUS_Y
    if rotation == 3:
        return width - 1 - FOCUS_Y, x
    return x, FOCUS_Y


class FocusController:
    def __init__(self) -> None:
        self.position: int | None = None

    def home_zero(self) -> None:
        """Use 0.00 as the focus reference"""
        self.position = None

        display = focus_display(adb.u2.connect(adb.DEVICE))

        for _ in range(HOME_TAPS):
            adb.tap(*focus_point(LEFT_EDGE_X, display))
            time.sleep(TAP_DELAY_S)

        self.position = 0

    def move_to(self, target: int) -> None:
        """Move to focus position from 0 to 200 (0.005 per unit) in least amount of taps needed"""
        if not 0 <= target <= 200:
            raise ValueError(f"Target must be between 0 and 200")

        if self.position is None:
            raise RuntimeError("Focus position unknown. Home first")

        difference = target - self.position
        if difference == 0:
            return

        device = adb.u2.connect(adb.DEVICE)
        open_focus_slider(device)
        display = focus_display(device)

        direction = 1 if difference > 0 else - 1
        full, remainder = divmod(abs(difference), MAX_TAP_STEPS)

        movements = [direction * MAX_TAP_STEPS] * full
        if remainder:
            movements.append(direction * remainder)

        try:
            for movement in movements:
                x = CENTER_X + movement * PIXELS_PER_HALF_STEP + direction
                x = max(LEFT_EDGE_X, min(RIGHT_EDGE_X, x))

                adb.tap(*focus_point(x, display))
                time.sleep(TAP_DELAY_S)
                self.position += movement

        except Exception:
            self.position = None
            raise

def focus_slider_open(device) -> bool:
        return bool(device(resourceId="com.sec.android.app.camera:id/focus_slider").exists)

def open_focus_slider(device) -> None:
    if focus_slider_open(device):
        return

    device(
        resourceId="com.sec.android.app.camera:id/pro_collapsed_item",
        description="FOCUS",
        clickable=True,
    ).click(timeout=5)

    slider = device(resourceId="com.sec.android.app.camera:id/focus_slider")
    if not slider.wait(timeout=5):
        raise RuntimeError("The focus slider did not open")
    time.sleep(TAP_DELAY_S)