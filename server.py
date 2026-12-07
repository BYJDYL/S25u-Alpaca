import itertools
import json
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from typing import ClassVar
import math

from . import adb, media

HTTP_PORT = 11111
DISCOVERY_PORT = 32227
DEVICE_NAME = "S25u-Alpaca Focuser"
DEVICE_ID = str(uuid.uuid5(uuid.NAMESPACE_OID, f"S25u-Alpaca:{uuid.getnode()}"))
CAMERA_NAME = "S25u-Alpaca Camera"
CAMERA_ID = str(uuid.uuid5(uuid.NAMESPACE_OID, f"S25u-Alpaca:Camera:{uuid.getnode()}"))
NO_VALUE = object()

class AlpacaError(Exception):
    def __init__(self, number: int, message: str):
        self.number = number
        super().__init__(message)

class FocuserDevice:
    def __init__(self, controller):
        self.controller = controller
        self.connected = False
        self.moving = False
        self.error = None
        self.lock = threading.Lock()

    def set_connected(self, value: bool):
        with self.lock:
            if self.moving: 
                raise AlpacaError(1035, "Cannot change connection during a move")

            if value and self.controller.position is None:
                raise AlpacaError(1026, "Focus must be homed first")

            if value and adb.run_adb("get-state") != "device":
                raise AlpacaError(0x500, "ADB device is not connected")

            self.connected = value

    def start_move(self, target: int):
        with self.lock:
            if not self.connected:
                raise AlpacaError(1031, "Focuser is not connected")
            if self.error:
                raise AlpacaError(0x500, self.error)
            if self.moving:
                raise AlpacaError(1035, "Focus move is already in progress")
            if self.controller.position is None:
                raise AlpacaError(1026, "Focus position unknown")
            if not 0 <= target <= 200:
                raise AlpacaError(1025, "Position must be 0..200")
            if target == self.controller.position:
                return
            self.moving = True

        try:
            threading.Thread(target=self._move, args=(target,), daemon=True).start()
        except Exception:
            with self.lock:
                self.moving = False
            raise

    def _move(self, target: int):
        try:
            self.controller.move_to(target)
        except Exception as exc:
            with self.lock:
                self.error = f"Focus move failed: {exc}"
        finally:
            with self.lock:
                self.moving = False

    def get(self, name: str):
        with self.lock:
            if name in ("ismoving", "position") and self.error:
                raise AlpacaError(0x500, self.error)

            values = {
                "connected": self.connected,
                "ismoving": self.moving,
                "position": self.controller.position,
            }

            if name in values:
                if values[name] is None:
                    raise AlpacaError(1026, "Focus position unkonwn")
                return values[name]

            values = {
                "absolute": True,
                "maxstep": 200,
                "maxincrement": 200,
                "tempcompavailable": False,
                "tempcomp": False,
                "name": DEVICE_NAME,
                "description": "Samsung S25 Ultra manual focus through ADB",
                "driverinfo": "S25u-Alpaca Python Focuser",
                "driverversion": "0.1",
                "interfaceversion": 3,
                "supportedactions": [],
            }

            if name in values:
                return values[name]
            if name in ("stepsize", "temperature"):
                raise AlpacaError(1024, f"{name} is not available")
            raise KeyError(name)

class CameraDevice:

    metadata = {
        "name": CAMERA_NAME,
        "description": "Samsung Galaxy S25 Ultra Pro Photo, monochrome green channel",
        "driverinfo": "S25u-Alpaca Python Camera",
        "driverversion": "0.1",
        "interfaceversion": 3,
        "supportedactions": [],
    }

    width = 4000
    height = 3000

    frame_settings = {
        "binx": 1,
        "biny": 1,
        "startx": 0,
        "starty": 0,
        "numx": width,
        "numy": height,
        "readoutmode": 0,
        "sensorname": "Samsung Galaxy S25 Ultra",
        "hasshutter": False,
        "canabortexposure": False,
        "canstopexposure": False,
    }

    frame_properties = {
        **frame_settings,
        "cameraxsize": width,
        "cameraysize": height,
        "maxbinx": 1,
        "maxbiny": 1,
        "canasymmetricbin": False,
        "sensortype": 0,
        "maxadu": 65520,
        "canfastreadout": False,
        "readoutmodes": ["Monochrome green"],
    }

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.exposing = False
        self.result = None
        self.error = None
        self.connected = False

    def start_exposure(self, duration: float) -> None:
        if not math.isfinite(duration) or duration <= 0:
            raise AlpacaError(1025, "Duration must be a positive finite number")

        with self.lock:
            if not self.connected:
                raise AlpacaError(1031, "Camera is not connected")
            
            if self.exposing:
                raise AlpacaError(1035, "Camera exposure is already in progress")
            self.result = None
            self.error = None
            self.exposing = True

        try:
            threading.Thread(target=self._expose, args=(duration,), daemon=True).start()
        except Exception as exc:
            with self.lock:
                self.error = f"Could not start exposure: {exc}"
                self.exposing = False
            raise

    def _expose(self, duration: float) -> None:
        result = None
        error = "Capture did not complete"
        try:
            path, green = capture_one(duration)
            expected_shape = (self.height, self.width)
            if green.shape != expected_shape:
                raise RuntimeError(f"Expected frame shape {expected_shape}, got {green.shape}")
            result = (path, green)
            error = None
        except Exception as exc:
            error = f"Capture failed: {exc}"
        finally:
            with self.lock:
                self.result = result
                self.error = error
                self.exposing = False

    def get(self, name: str):
        if name in self.metadata:
            return self.metadata[name]

        if name not in ("imageready", "imagearray", "connected") and name not in self.frame_properties:
            raise KeyError(name)

        with self.lock:
            if name == "connected":
                return self.connected

            if not self.connected:
                raise AlpacaError(1031, "Camera is not connected")

            if self.error is not None:
                raise AlpacaError(0x500, self.error)

            if name in self.frame_properties:
                return self.frame_properties[name]

            if name == "imageready":
                return self.result is not None

            if self.result is None:
                raise AlpacaError(1035, "No image is ready")

            _, green = self.result
            return green.T

    def set_connected(self, value: bool) -> None:
        with self.lock:
            if value == self.connected:
                return
            if self.exposing:
                raise AlpacaError(1035, "Cannot change connection during an exposure")
            if value and adb.run_adb("get-state") != "device":
                raise AlpacaError(0x500, "ADB device is not connected")

            self.connected = value
            self.result = None
            self.error = None

    def set_frame_setting(self, name: str, value: int) -> None:
        with self.lock:
            if not self.connected:
                raise AlpacaError(1031, "Camera is not connected")
            expected = self.frame_settings[name]
            if value != expected:
                raise AlpacaError(1025, f"{name} must be {expected}")
    

class AlpacaHandler(BaseHTTPRequestHandler):
    device: ClassVar[FocuserDevice]
    camera: ClassVar[CameraDevice]
    transactions = itertools.count(1)

    def do_GET(self):
        self.handle_request("GET")

    def do_PUT(self):
        self.handle_request("PUT")

    def send_json(self, client_txid, value=NO_VALUE, error=0, message=""):
        payload = {
            "ClientTransactionID": client_txid,
            "ServerTransactionID": next(self.transactions),
            "ErrorNumber": error,
            "ErrorMessage": message,
        }

        if value is not NO_VALUE:
            payload["Value"] = value

        data = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_request(self, method):
        url = urlsplit(self.path)
        params = parse_qs(url.query, keep_blank_values=True)

        if method == "PUT":
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096:
                self.send_error(413)
                return
            params.update(parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True))

        params = {k.lower(): v[-1] for k, v in params.items()}

        client_txid = 0

        try:
            client_txid = int(params.get("clienttransactionid", "0"))

            if method == "GET":
                if url.path == "/management/apiversions":
                    return self.send_json(client_txid, [1])

                if url.path == "/management/v1/description":
                    return self.send_json(client_txid, {
                        "ServerName": "S25u-Alpaca",
                        "Manufacturer": "BYJDYL",
                        "ManufacturerVersion": "0.1",
                        "Location": "Windows PC",
                    })

                if url.path == "/management/v1/configureddevices":
                    return self.send_json(client_txid, [{
                        "DeviceName": DEVICE_NAME,
                        "DeviceType": "Focuser",
                        "DeviceNumber": 0,
                        "UniqueID": DEVICE_ID,
                    }, {
                        "DeviceName": CAMERA_NAME,
                        "DeviceType": "Camera",
                        "DeviceNumber": 0,
                        "UniqueID": CAMERA_ID,
                    }])

            camera_prefix = "/api/v1/camera/0/"
            if url.path.startswith(camera_prefix):
                command = url.path[len(camera_prefix):]

                if method == "GET":
                    try:
                        value = self.camera.get(command)
                    except KeyError as exc:
                        raise AlpacaError(1024, f"Camera property {command} is unavailable") from exc

                    if command == "imagearray":
                        return self.send_image_array(client_txid, value)
                    return self.send_json(client_txid, value)

                if command == "connected":
                    connected = params.get("connected", "").lower()
                    if connected not in ("true", "false"):
                        raise ValueError("Connected must be true or false")
                    self.camera.set_connected(connected == "true")
                elif command in self.camera.frame_settings:
                    self.camera.set_frame_setting(command, int(params[command]))
                elif command == "startexposure":
                    if params.get("light", "").lower() not in ("true", "false"):
                        raise ValueError("Light must be true or false")
                    self.camera.start_exposure(float(params["duration"]))
                else:
                    raise AlpacaError(1024, f"Camera command {command} is unavailable")

                return self.send_json(client_txid)

            prefix = "/api/v1/focuser/0/"
            if not url.path.startswith(prefix):
                self.send_error(404, "Unknown endpoint")
                return

            command = url.path[len(prefix):]
            if method == "GET":
                return self.send_json(client_txid, self.device.get(command))

            if command == "connected":
                value = params.get("connected", "").lower()
                if value not in ("true", "false"):
                    raise ValueError("Connected must be true or false")
                
                self.device.set_connected(value == "true")

            elif command == "move":
                self.device.start_move(int(params["position"]))

            elif command == "halt":
                raise AlpacaError(1024, "Halt is not implemented")

            elif command == "tempcomp":
                raise AlpacaError(1024, "Temperature compensation unavailable")

            else:
                self.send_error(404, "Unknown focuser command")
                return

            self.send_json(client_txid)

        except (ValueError, KeyError, UnicodeDecodeError):
            self.send_error(400, "Invalid or missing request parameter")
        except AlpacaError as exc:
            self.send_json(client_txid, error=exc.number, message=str(exc))
        except RuntimeError as exc:
            self.send_json(client_txid, error=0x500, message=str(exc))

    def send_image_array(self, client_txid, image):
        payload = {
            "ClientTransactionID": client_txid,
            "ServerTransactionID": next(self.transactions),
            "ErrorNumber": 0,
            "ErrorMessage": "",
            "Type": 2,
            "Rank": 2,
        }
        header = json.dumps(payload).encode("utf-8")
        self.close_connection = True

        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Connection", "close")
            self.end_headers()

            self.wfile.write(header[:-1] + b',"Value":[')
            for index, column in enumerate(image):
                data = json.dumps(column.tolist(), separators=(",", ":")).encode("ascii")
                self.wfile.write(b"," + data if index else data)
            self.wfile.write(b"]}")
        except ConnectionError:
            return

def discovery_loop():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp.bind(("", DISCOVERY_PORT))

        while True:
            request, address = udp.recvfrom(1024)
            if request[:16] == b"alpacadiscovery1":
                udp.sendto(
                    json.dumps({"AlpacaPort": HTTP_PORT}).encode(), 
                    address,
                ) 


def serve(controller):
    AlpacaHandler.device = FocuserDevice(controller)
    AlpacaHandler.camera = CameraDevice()
    threading.Thread(target=discovery_loop, daemon=True).start()

    with ThreadingHTTPServer(("", HTTP_PORT), AlpacaHandler) as httpd:
        print(f"Alpaca focuser on port {HTTP_PORT}. Ctrl+C to stop")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("Server stopped")


def capture_one(exposure_s: float):
    if not math.isfinite(exposure_s) or exposure_s <= 0:
        raise ValueError("Exposure must be a positive finite number of seconds")

    shutter = adb.pro_photo_shutter()
    if not shutter.wait(timeout=3):
        raise RuntimeError("Pro Photo shutter is unavailable")
    x, y = shutter.center()

    before = media.list_dngs()
    adb.tap(int(x), int(y))

    remote_path = media.wait_for_new_dng(before, timeout=exposure_s + 30.0)
    local_path = media.pull_dng(remote_path)
    return local_path, media.read_dng_green(local_path)