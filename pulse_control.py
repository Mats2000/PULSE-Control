"""PULSE Control: XIAO nRF52840 Sense BLE to OSC/MIDI prototype."""
import asyncio
import ctypes
import json
import math
import os
import queue
import re
import struct
import sys
import threading
import time
import tkinter as tk
import uuid
import unicodedata
from pathlib import Path
from tkinter import ttk

from bleak import BleakClient, BleakScanner
import mido
from pythonosc.udp_client import SimpleUDPClient
from poses import BUTTON_OPTIONS, PoseTracker, summarize_training, validate_pose

SERVICE = "b7cf0001-734f-4e32-8934-a6874ee1ba02"
CHARACTERISTIC = "b7cf0002-734f-4e32-8934-a6874ee1ba02"
BATTERY_CHARACTERISTIC = "b7cf0003-734f-4e32-8934-a6874ee1ba02"
PACKET = struct.Struct("<BBHhhhhhhhh")
BATTERY_PACKET = struct.Struct("<HB")
INK, LIGHT, MUTED, LINE = "#171d3a", "#e6e9f6", "#9ca3c6", "#414968"
SURFACE, INPUT, BLUE, PINK = "#202944", "#283451", "#94abf9", "#ff00ff"


def app_resource(name):
    return Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / name


def settings_path(name):
    override = os.environ.get("PULSE_SETTINGS_DIR")
    if override:
        return Path(override) / name
    if not getattr(sys, "frozen", False):
        return Path(__file__).with_name(name)
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "SENTIA Instruments" / "PULSE Control" / name


def write_settings(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def register_fonts():
    """Register bundled fonts for this process without installing them system-wide."""
    font_dir = app_resource("fonts")
    for name in ("Exo2-Regular.otf", "Exo2-Bold.otf", "Sora-Regular.ttf", "Sora-SemiBold.ttf"):
        path = font_dir / name
        if not path.is_file():
            continue
        try:
            if sys.platform == "darwin":
                cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
                ct = ctypes.CDLL("/System/Library/Frameworks/CoreText.framework/CoreText")
                cf.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
                cf.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_bool]
                cf.CFRelease.argtypes = [ctypes.c_void_p]
                ct.CTFontManagerRegisterFontsForURL.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
                raw = bytes(str(path), "utf-8")
                url = cf.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), False)
                if url:
                    ct.CTFontManagerRegisterFontsForURL(url, 1, None)  # process scope
                    cf.CFRelease(url)
            elif sys.platform == "win32":
                add_font = ctypes.windll.gdi32.AddFontResourceExW
                add_font.argtypes = [ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_void_p]
                add_font.restype = ctypes.c_int
                add_font(str(path), 0x10, None)  # private to this process
        except (OSError, AttributeError):
            pass  # Tk falls back to the platform default if font loading is unavailable.


def decode(data):
    if len(data) != PACKET.size:
        raise ValueError(f"Expected {PACKET.size} bytes, received {len(data)}")
    version, flags, sequence, roll, pitch, ax, ay, az, gx, gy, gz = PACKET.unpack(data)
    if version != 1:
        raise ValueError(f"Unsupported glove protocol version {version}")
    return {"roll": roll / 100, "pitch": pitch / 100,
            "button": bool(flags & 1), "imu": bool(flags & 2), "seq": sequence,
            "accel": (ax / 1000, ay / 1000, az / 1000),
            "gyro": (gx / 10, gy / 10, gz / 10)}


def decode_battery(data):
    if len(data) != BATTERY_PACKET.size:
        raise ValueError("Invalid battery data")
    mv, percent = BATTERY_PACKET.unpack(data)
    if percent == 255 and mv == 0:
        return None
    if not 2700 <= mv <= 4400 or percent > 100:
        raise ValueError("Invalid battery data")
    return mv, percent


DEFAULT_RANGES = {
    axis: {"in_min": -90.0, "in_max": 90.0, "osc_min": -90.0,
           "osc_max": 90.0, "midi_min": 0, "midi_max": 127}
    for axis in ("roll", "pitch")
}
RANGE_FIELDS = ("in_min", "in_max", "osc_min", "osc_max", "midi_min", "midi_max")


def validate_ranges(values):
    validated = {}
    for axis in ("roll", "pitch"):
        try:
            numbers = {key: float(values[axis][key]) for key in RANGE_FIELDS}
        except (TypeError, ValueError, KeyError):
            raise ValueError(f"{axis.title()}: enter a number in every range field.") from None
        if not all(math.isfinite(v) for v in numbers.values()):
            raise ValueError(f"{axis.title()}: values must be finite numbers.")
        if numbers["in_min"] >= numbers["in_max"]:
            raise ValueError(f"{axis.title()}: movement minimum must be less than maximum.")
        if any(abs(numbers[k]) > 1e9 for k in ("in_min", "in_max", "osc_min", "osc_max")):
            raise ValueError(f"{axis.title()}: values must be between -1 billion and 1 billion.")
        for key in ("midi_min", "midi_max"):
            if not 0 <= numbers[key] <= 127 or not numbers[key].is_integer():
                raise ValueError(f"{axis.title()}: MIDI endpoints must be whole numbers from 0 to 127.")
            numbers[key] = int(numbers[key])
        validated[axis] = numbers
    return validated


def map_value(value, in_min, in_max, out_min, out_max):
    fraction = max(0.0, min(1.0, (value - in_min) / (in_max - in_min)))
    return out_min + fraction * (out_max - out_min)


def mapped_outputs(value, config):
    args = (value, config["in_min"], config["in_max"])
    return (map_value(*args, config["osc_min"], config["osc_max"]),
            int(round(map_value(*args, config["midi_min"], config["midi_max"]))))


TOLERANCES = {f"±{n}°": float(n) for n in range(5, 91, 5)}
DEFAULT_TOLERANCE = "±20°"


class CalibrationHold:
    """Fire once after three seconds of continuous, live button samples."""
    def __init__(self):
        self.reset()

    def reset(self):
        self.started = None
        self.last_sample = None
        self.fired = False

    def update(self, pressed, imu_ok, connected, now):
        if not pressed or not imu_ok or not connected:
            self.reset()
            return False
        if self.last_sample is not None and now - self.last_sample > 0.5:
            self.reset()  # A data gap cannot count as a continuous button hold.
        if self.started is None:
            self.started = now
        self.last_sample = now
        if not self.fired and now - self.started >= 3.0:
            self.fired = True
            return True
        return False


def captured_bounds(roll, pitch, tolerance):
    if not all(math.isfinite(x) for x in (roll, pitch, tolerance)) or not 0 < tolerance <= 180:
        raise ValueError("Invalid hand position or tolerance.")
    return {"roll_min": roll - tolerance, "roll_max": roll + tolerance,
            "pitch_min": pitch - tolerance, "pitch_max": pitch + tolerance}


def automatic_osc_address(name, existing):
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_") or "position"
    base = "/pulse/position/" + slug
    address, suffix = base, 2
    while address in existing:
        address = f"{base}_{suffix}"
        suffix += 1
    return address


def starter_positions(existing):
    """Starting estimates relative to palm-down zero; users can retrain each one."""
    definitions = [("Down", 0, -45), ("Left", -45, 0), ("Right", 45, 0),
                   ("Up", 0, 45), ("Flat", 0, 0), ("Palm flipped", 180, 0)]
    result = []
    names = {p["name"].casefold() for p in existing}
    addresses = {p["osc"] for p in existing}
    notes = {p["note"] for p in existing}
    for name, roll, pitch in definitions:
        if name.casefold() in names:
            continue
        note = next((n for n in range(64, 128) if n not in notes), 64)
        address = automatic_osc_address(name, addresses)
        pose = {"id": uuid.uuid4().hex, "name": name, "button": "Pressed",
                "note": note, "osc": address, "examples": [{"roll": roll, "pitch": pitch}],
                "tolerance": 20.0, **captured_bounds(roll, pitch, 20.0)}
        result.append(validate_pose(pose))
        names.add(name.casefold()); addresses.add(address); notes.add(note)
    return result


class GloveWorker:
    def __init__(self, events):
        self.events = events
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.devices = {}
        self.client = None
        self.auto_enabled = False
        self.awaiting_choice = False
        self.scanning = False
        self.connecting = False
        self.auto_task = None

    def run(self, coro):
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    async def scan(self, connect_if_single=False):
        if self.scanning:
            return
        self.scanning = True
        self.events.put(("status", "Scanning for PULSE gloves…"))
        try:
            devices = await BleakScanner.discover(timeout=6, return_adv=True,
                                                   service_uuids=[SERVICE])
            self.devices = {d.address: d for d, adv in devices.values()
                            if (d.name and "PULSE" in d.name.upper()) or
                            SERVICE in [s.lower() for s in adv.service_uuids]}
            self.events.put(("devices", list(self.devices.values())))
            if connect_if_single and self.auto_enabled and len(self.devices) == 1:
                await self.connect(next(iter(self.devices)))
            elif connect_if_single and len(self.devices) > 1:
                self.awaiting_choice = True
                self.events.put(("status", "Choose a glove, then connect"))
        except Exception as e:
            self.events.put(("error", f"Bluetooth scan failed: {e}"))
        finally:
            self.scanning = False

    async def connect(self, address):
        if self.connecting:
            return
        self.connecting = True
        try:
            if self.client and self.client.is_connected:
                if self.client.address == address:
                    return
                await self.client.disconnect()
            device = self.devices.get(address)
            if device is None:
                raise RuntimeError("Scan and select a glove first.")
            self.events.put(("status", "Connecting…"))
            self.client = BleakClient(device, disconnected_callback=self.disconnected)
            await self.client.connect(timeout=15)
            await self.client.start_notify(CHARACTERISTIC, self.notification)
            self.events.put(("connected", device.name or "PULSE Glove"))
            try:
                await self.client.start_notify(BATTERY_CHARACTERISTIC, self.battery_notification)
                self.battery_notification(None, await self.client.read_gatt_char(BATTERY_CHARACTERISTIC))
            except Exception:
                # Older firmware has no battery characteristic; motion still works.
                self.events.put(("battery", None))
        except Exception as e:
            self.events.put(("error", f"Connection failed: {e}"))
        finally:
            self.connecting = False

    async def enable_auto(self):
        self.auto_enabled = True
        self.awaiting_choice = False
        if not self.auto_task or self.auto_task.done():
            self.auto_task = asyncio.create_task(self.auto_loop())

    async def auto_loop(self):
        while self.auto_enabled:
            if not self.awaiting_choice and not self.connecting and not (self.client and self.client.is_connected):
                await self.scan(connect_if_single=True)
            await asyncio.sleep(4)

    async def connect_selected(self, address):
        self.auto_enabled = True
        self.awaiting_choice = False
        await self.connect(address)
        if not self.auto_task or self.auto_task.done():
            self.auto_task = asyncio.create_task(self.auto_loop())

    def disconnected(self, _client):
        self.events.put(("disconnected", None))

    def notification(self, _sender, data):
        try:
            self.events.put(("sample", decode(data)))
        except ValueError as e:
            self.events.put(("error", f"Invalid glove data: {e}"))

    def battery_notification(self, _sender, data):
        try:
            self.events.put(("battery", decode_battery(data)))
        except ValueError:
            self.events.put(("battery", None))

    async def disconnect(self):
        self.auto_enabled = False
        if self.client and self.client.is_connected:
            await self.client.disconnect()


class PulseApp:
    def __init__(self, root):
        self.root = root
        root.title("PULSE Control — SENTIA Instruments")
        root.geometry("1040x850")
        root.minsize(900, 780)
        root.configure(bg=INK)
        self.events = queue.Queue()
        self.worker = GloveWorker(self.events)
        self.devices = []
        self.sample = None
        self.offset_roll = self.offset_pitch = 0.0
        self.calibration_file = settings_path("pulse_calibration.json")
        try:
            if self.calibration_file.exists():
                saved_zero = json.loads(self.calibration_file.read_text(encoding="utf-8"))
                roll_zero, pitch_zero = float(saved_zero["roll"]), float(saved_zero["pitch"])
                if not all(math.isfinite(v) and abs(v) <= 360 for v in (roll_zero, pitch_zero)):
                    raise ValueError("Invalid calibration")
                self.offset_roll, self.offset_pitch = roll_zero, pitch_zero
        except (OSError, ValueError, TypeError, KeyError):
            pass
        self.last_button = False
        self.calibration_hold = CalibrationHold()
        self.midi_port = None
        self.midi_sources = {}
        self.pose_midi_sent = set()
        self.pose_osc_sent = set()
        self.last_cc = (None, None)
        self.osc = None
        self.osc_address = None
        self.osc_target = ("127.0.0.1", 9000)
        self.connected = False
        self.host = tk.StringVar(value="127.0.0.1")
        self.port = tk.StringVar(value="9000")
        self.osc_status = tk.StringVar(value="OSC → 127.0.0.1:9000")
        self.osc_enabled = tk.BooleanVar(value=True)
        self.midi_enabled = tk.BooleanVar(value=False)
        self.preferences_file = settings_path("pulse_preferences.json")
        button_connected = False
        try:
            if self.preferences_file.exists():
                saved_preferences = json.loads(self.preferences_file.read_text(encoding="utf-8"))
                button_connected = saved_preferences.get("button_connected") is True
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        self.button_connected = tk.BooleanVar(value=button_connected)
        self.button_label = tk.StringVar(value="Button must be" if button_connected else "Button ignored (not connected)")
        self.button_hint = tk.StringVar(value="Or hold glove button for 3 seconds" if button_connected else "Use the on-screen button to set zero")
        self.auto_midi = True
        self.selected_device = tk.StringVar()
        self.selected_midi = tk.StringVar()
        self.midi_status = tk.StringVar(value="MIDI is off")
        self.roll_text = tk.StringVar(value="—")
        self.pitch_text = tk.StringVar(value="—")
        self.button_text = tk.StringVar(value="RELEASED" if button_connected else "NOT CONNECTED")
        self.status = tk.StringVar(value="Ready to scan")
        self.battery_text = tk.StringVar(value="Battery: —")
        self.detail = tk.StringVar(value="Connect your glove to begin")
        self.mapping_notice = tk.StringVar(value="Edit the ranges, then press Apply. Output endpoints can be reversed.")
        self.mapping_file = settings_path("pulse_mappings.json")
        self.ranges = {axis: config.copy() for axis, config in DEFAULT_RANGES.items()}
        try:
            if self.mapping_file.exists():
                self.ranges = validate_ranges(json.loads(self.mapping_file.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            self.mapping_notice.set("Saved ranges could not be read; defaults are shown.")
        self.range_vars = {axis: {key: tk.StringVar(value=str(self.ranges[axis][key]))
                                   for key in RANGE_FIELDS} for axis in ("roll", "pitch")}
        self.output_text = {axis: tk.StringVar(value="OSC —  ·  MIDI —") for axis in ("roll", "pitch")}
        self.pose_file = settings_path("pulse_poses.json")
        self.starter_marker = settings_path("pulse_starters_added.json")
        self.poses = []
        self.pose_tracker = PoseTracker()
        self.pose_active_text = tk.StringVar(value="No active position")
        self.pose_notice = tk.StringVar(value="Record examples, name the position, then save.")
        self.pose_capture_text = tk.StringVar(value="No examples yet")
        self.pose_tolerance = tk.StringVar(value=DEFAULT_TOLERANCE)
        self.pose_captured = False
        self.pose_examples = []
        self.training_samples = []
        self.training_phase = "idle"
        self.training_generation = 0
        self.training_replaces = False
        self.training_target = None
        self.pose_details_window = None
        self.pose_vars = {k: tk.StringVar(value=v) for k, v in {
            "name": "", "roll_min": "", "roll_max": "", "pitch_min": "", "pitch_max": "",
            "button": "Pressed", "osc": "", "note": "64"}.items()}
        poses_readable = True
        try:
            if self.pose_file.exists():
                saved = json.loads(self.pose_file.read_text(encoding="utf-8"))
                if not isinstance(saved, list):
                    raise ValueError("Expected a list of positions")
                self.poses = [validate_pose(p) for p in saved]
                if (len({p["id"] for p in self.poses}) != len(self.poses) or
                        len({p["osc"] for p in self.poses}) != len(self.poses)):
                    raise ValueError("Duplicate position IDs or OSC addresses")
        except (OSError, ValueError, TypeError, AttributeError):
            self.poses = []
            poses_readable = False
            self.pose_notice.set("Saved positions could not be read.")
        if poses_readable and not self.starter_marker.exists():
            self.poses.extend(starter_positions(self.poses))
            if self.save_poses_file():
                try:
                    write_settings(self.starter_marker, {"added": True})
                except OSError:
                    pass
            self.pose_notice.set("Starter positions are estimates. Retrain them for your glove.")
        self._style()
        self._build()
        self.refresh_midi()
        preferred = self.preferred_midi_output(list(self.midi_select["values"]))
        if preferred:
            self.selected_midi.set(preferred)
            self.midi_enabled.set(True)
            self.change_midi(manual=False)
        elif sys.platform == "win32":
            self.midi_status.set("MIDI needs a loopback port; choose one above.")
        self.worker.run(self.worker.enable_auto())
        self.root.after(5000, self.retry_midi)
        self.root.after(20, self.poll)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure("TFrame", background=INK)
        s.configure("Card.TFrame", background=INK)
        s.configure("TLabel", background=INK, foreground=LIGHT, font=("Sora", 11))
        s.configure("Card.TLabel", background=INK, foreground=LIGHT, font=("Sora", 11))
        s.configure("Dim.TLabel", background=INK, foreground=MUTED, font=("Sora", 10))
        s.configure("Title.TLabel", background=INK, foreground=LIGHT, font=("Exo 2.0", 27, "bold"))
        s.configure("Metric.TLabel", background=INK, foreground=LIGHT, font=("Exo 2.0", 29, "bold"))
        s.configure("TButton", font=("Sora", 10), padding=(11, 7), background=SURFACE, foreground=LIGHT, bordercolor=LINE, relief="solid")
        s.map("TButton", background=[("active", "#35415e")], foreground=[("disabled", MUTED)])
        s.configure("TCheckbutton", background=INK, foreground=LIGHT, font=("Sora", 10))
        s.map("TCheckbutton", background=[("active", INK)], foreground=[("active", LIGHT)])
        s.configure("TEntry", padding=5, fieldbackground=INPUT, foreground=LIGHT, insertcolor=LIGHT, bordercolor=LINE)
        s.configure("TCombobox", padding=4, fieldbackground=INPUT, foreground=LIGHT, background=SURFACE, arrowcolor=LIGHT, bordercolor=LINE)
        s.map("TCombobox", fieldbackground=[("readonly", INPUT)], foreground=[("readonly", LIGHT)], selectbackground=[("readonly", INPUT)], selectforeground=[("readonly", LIGHT)])
        s.configure("TNotebook", background=INK, borderwidth=0)
        s.configure("TNotebook.Tab", background=SURFACE, foreground=MUTED, padding=(12, 6), font=("Sora", 10))
        s.map("TNotebook.Tab", background=[("selected", INPUT)], foreground=[("selected", LIGHT)])
        s.configure("TSeparator", background=LINE)

    def card(self, parent):
        ttk.Separator(parent).pack(fill="x", pady=(8, 1))
        f = ttk.Frame(parent, style="Card.TFrame", padding=(0, 6))
        f.pack(fill="x")
        return f

    def _build(self):
        main = ttk.Frame(self.root, padding=(24, 14))
        main.pack(fill="both", expand=True)
        header = ttk.Frame(main); header.pack(fill="x")
        header_left = ttk.Frame(header); header_left.pack(side="left")
        ttk.Label(header_left, text="PULSE Control", style="Title.TLabel").pack(anchor="w")
        ttk.Label(header_left, text="Powered by SENTIA Instruments", foreground=MUTED, font=("Sora", 10)).pack(anchor="w")
        brand = ttk.Frame(header); brand.pack(side="right")
        try:
            self.logo = tk.PhotoImage(file=str(app_resource("sentia_logo.png")))
            ttk.Label(brand, image=self.logo).pack(anchor="e")
        except tk.TclError:
            ttk.Label(brand, text="SENTIA INSTRUMENTS", foreground=LIGHT, font=("Exo 2.0", 12, "bold")).pack(anchor="e")
        ttk.Label(brand, textvariable=self.status, foreground=MUTED, font=("Sora", 10)).pack(anchor="e", pady=(4, 0))
        c = self.card(main)
        ttk.Label(c, text="YOUR GLOVE", style="Dim.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.device_select = ttk.Combobox(c, textvariable=self.selected_device, state="readonly", width=42)
        self.device_select.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(c, text="Refresh list", command=lambda: self.worker.run(self.worker.scan())).grid(row=1, column=1, padx=3)
        ttk.Button(c, text="Connect glove", command=self.connect).grid(row=1, column=2, padx=3)
        ttk.Button(c, text="Disconnect", command=lambda: self.worker.run(self.worker.disconnect())).grid(row=1, column=3, padx=3)
        ttk.Label(c, textvariable=self.detail, style="Dim.TLabel").grid(row=2, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Label(c, textvariable=self.battery_text, style="Dim.TLabel").grid(row=2, column=3, sticky="e", pady=(8, 0))
        c.columnconfigure(0, weight=1)
        metrics = self.card(main)
        ttk.Label(metrics, text="LIVE MOTION", style="Dim.TLabel").grid(row=0, column=0, sticky="w", columnspan=3)
        for col, title, var in [(0, "ROLL", self.roll_text), (1, "PITCH", self.pitch_text), (2, "BUTTON", self.button_text)]:
            ttk.Label(metrics, text=title, style="Dim.TLabel").grid(row=1, column=col, sticky="w", pady=(10, 0))
            style = "Metric.TLabel" if col < 2 else "Card.TLabel"
            ttk.Label(metrics, textvariable=var, style=style).grid(row=2, column=col, sticky="w", padx=(0, 35))
            metrics.columnconfigure(col, weight=1)
        ttk.Button(metrics, text="Set current hand as zero", command=self.zero).grid(row=3, column=0, sticky="w", pady=(10, 0))
        ttk.Label(metrics, textvariable=self.button_hint, style="Dim.TLabel").grid(row=3, column=1, sticky="w", pady=(10, 0))
        ttk.Checkbutton(metrics, text="Button connected", variable=self.button_connected, command=self.change_button_connected).grid(row=3, column=2, sticky="w", pady=(10, 0))
        ttk.Label(metrics, textvariable=self.output_text["roll"], style="Dim.TLabel").grid(row=4, column=0, sticky="w", pady=(5, 0))
        ttk.Label(metrics, textvariable=self.output_text["pitch"], style="Dim.TLabel").grid(row=4, column=1, sticky="w", pady=(5, 0))
        ttk.Label(metrics, textvariable=self.pose_active_text, style="Dim.TLabel").grid(row=4, column=2, sticky="w", pady=(5, 0))
        c = self.card(main)
        ttk.Label(c, text="OUTPUTS", style="Dim.TLabel").grid(row=0, column=0, columnspan=6, sticky="w", pady=(0, 8))
        ttk.Checkbutton(c, text="OSC", variable=self.osc_enabled, command=self.change_osc).grid(row=1, column=0, sticky="w", padx=(0, 14))
        ttk.Label(c, text="Host", style="Card.TLabel").grid(row=1, column=1, sticky="e", padx=(0, 5))
        host_entry = ttk.Entry(c, textvariable=self.host, width=18)
        host_entry.grid(row=1, column=2, sticky="w", padx=(0, 10))
        ttk.Label(c, text="Port", style="Card.TLabel").grid(row=1, column=3, padx=(0, 5))
        port_entry = ttk.Entry(c, textvariable=self.port, width=8)
        port_entry.grid(row=1, column=4, sticky="w")
        for entry in (host_entry, port_entry):
            entry.bind("<FocusOut>", self.commit_osc_destination)
            entry.bind("<Return>", self.commit_osc_destination)
        ttk.Label(c, textvariable=self.osc_status, style="Dim.TLabel").grid(row=2, column=1, columnspan=5, sticky="w", pady=(5, 12))
        ttk.Checkbutton(c, text="MIDI", variable=self.midi_enabled, command=self.change_midi).grid(row=3, column=0, sticky="w")
        self.midi_select = ttk.Combobox(c, textvariable=self.selected_midi, state="readonly", width=36)
        self.midi_select.grid(row=3, column=1, columnspan=4, sticky="ew", padx=(0, 8))
        self.midi_select.bind("<<ComboboxSelected>>", lambda _: self.change_midi())
        ttk.Button(c, text="Refresh", command=self.refresh_midi).grid(row=3, column=5)
        ttk.Label(c, textvariable=self.midi_status, style="Dim.TLabel").grid(row=4, column=1, columnspan=5, sticky="w", pady=(5, 0))
        ttk.Separator(main).pack(fill="x", pady=(8, 8))
        notebook = ttk.Notebook(main)
        notebook.pack(fill="both", expand=True)
        mapping = ttk.Frame(notebook, style="Card.TFrame", padding=(10, 8))
        positions = ttk.Frame(notebook, style="Card.TFrame", padding=(10, 8))
        notebook.add(positions, text="Hand positions")
        notebook.add(mapping, text="Motion ranges")
        ttk.Label(mapping, text="MOVEMENT TO OSC / MIDI", style="Dim.TLabel").grid(row=0, column=0, columnspan=7, sticky="w", pady=(0, 5))
        for col, label in enumerate(("AXIS", "MOVEMENT MIN °", "MOVEMENT MAX °", "OSC FROM", "OSC TO", "MIDI FROM", "MIDI TO")):
            ttk.Label(mapping, text=label, style="Dim.TLabel").grid(row=1, column=col, sticky="w", padx=(0, 8), pady=(0, 4))
        for row, axis in enumerate(("roll", "pitch"), start=2):
            ttk.Label(mapping, text=axis.upper(), style="Card.TLabel").grid(row=row, column=0, sticky="w", padx=(0, 14))
            for col, key in enumerate(RANGE_FIELDS, start=1):
                ttk.Entry(mapping, textvariable=self.range_vars[axis][key], width=11).grid(row=row, column=col, sticky="ew", padx=(0, 8), pady=3)
                mapping.columnconfigure(col, weight=1)
        ttk.Button(mapping, text="Apply ranges", command=self.apply_ranges).grid(row=4, column=0, columnspan=2, sticky="w", pady=(7, 0))
        ttk.Label(mapping, textvariable=self.mapping_notice, style="Dim.TLabel").grid(row=4, column=2, columnspan=5, sticky="w", pady=(7, 0))
        self._build_positions(positions)

    def _build_positions(self, parent):
        ttk.Label(parent, text="YOUR POSITIONS", style="Dim.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 7))
        ttk.Label(parent, text="1  Select a position, then calibrate it to your hand", style="Card.TLabel").grid(row=0, column=1, columnspan=5, sticky="w", pady=(0, 7))
        self.pose_list = tk.Listbox(parent, height=7, width=22, bg=INPUT, fg=LIGHT,
                                    selectbackground="#495d80", selectforeground=LIGHT,
                                    highlightthickness=1, highlightbackground=LINE,
                                    relief="flat", font=("Sora", 10), exportselection=False)
        self.pose_list.grid(row=1, column=0, rowspan=6, sticky="nsew", padx=(0, 18))
        self.pose_list.bind("<<ListboxSelect>>", self.select_pose)
        capture = ttk.Frame(parent); capture.grid(row=1, column=1, columnspan=5, sticky="ew", pady=(0, 6))
        ttk.Button(capture, text="Calibrate position", command=self.calibrate_position).pack(side="left", padx=(0, 8))
        ttk.Button(capture, text="Add example", command=self.capture_pose).pack(side="left", padx=(0, 8))
        ttk.Label(capture, textvariable=self.pose_capture_text, style="Dim.TLabel").pack(side="left")
        ttk.Button(capture, text="Undo last", command=self.undo_example).pack(side="right")
        form = ttk.Frame(parent); form.grid(row=2, column=1, columnspan=5, sticky="ew")
        ttk.Label(form, text="2  Name", style="Dim.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10))
        ttk.Label(form, textvariable=self.button_label, style="Dim.TLabel").grid(row=0, column=1, sticky="w", padx=(0, 10))
        ttk.Label(form, text="Accepted range", style="Dim.TLabel").grid(row=0, column=2, sticky="w", padx=(0, 10))
        ttk.Entry(form, textvariable=self.pose_vars["name"], width=22).grid(row=1, column=0, sticky="ew", padx=(0, 10), pady=(3, 7))
        self.pose_button_select = ttk.Combobox(form, textvariable=self.pose_vars["button"], values=BUTTON_OPTIONS, state="readonly" if self.button_connected.get() else "disabled", width=12)
        self.pose_button_select.grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=(3, 7))
        tolerance = ttk.Combobox(form, textvariable=self.pose_tolerance, values=(*TOLERANCES, "Custom"), state="readonly", width=16)
        tolerance.grid(row=1, column=2, sticky="ew", pady=(3, 7))
        tolerance.bind("<<ComboboxSelected>>", self.change_tolerance)
        for col in range(3): form.columnconfigure(col, weight=1)
        ttk.Label(parent, text="3  When this position is active", style="Dim.TLabel").grid(row=3, column=1, columnspan=5, sticky="w")
        outputs = ttk.Frame(parent); outputs.grid(row=4, column=1, columnspan=5, sticky="ew", pady=(3, 5))
        ttk.Label(outputs, text="OSC", style="Card.TLabel").pack(side="left", padx=(0, 5))
        ttk.Entry(outputs, textvariable=self.pose_vars["osc"], width=30).pack(side="left", padx=(0, 14))
        ttk.Label(outputs, text="MIDI note", style="Card.TLabel").pack(side="left", padx=(0, 5))
        ttk.Entry(outputs, textvariable=self.pose_vars["note"], width=5).pack(side="left")
        ttk.Label(outputs, text="OSC name is automatic if blank", style="Dim.TLabel").pack(side="left", padx=(12, 0))
        actions = ttk.Frame(parent); actions.grid(row=5, column=1, columnspan=5, sticky="w", pady=(2, 0))
        ttk.Button(actions, text="Save position", command=self.save_pose).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="New", command=self.new_pose).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Delete", command=self.delete_pose).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Fine-tune angles", command=self.open_pose_details).pack(side="left")
        ttk.Label(parent, textvariable=self.pose_notice, style="Dim.TLabel").grid(row=6, column=1, columnspan=5, sticky="w", pady=(4, 0))
        parent.columnconfigure(1, weight=1)
        self.refresh_poses()

    def apply_ranges(self):
        try:
            values = {axis: {key: var.get().strip() for key, var in fields.items()}
                      for axis, fields in self.range_vars.items()}
            new_ranges = validate_ranges(values)
        except ValueError as e:
            self.mapping_notice.set(str(e))
            return
        self.ranges = new_ranges
        self.last_cc = (None, None)
        try:
            write_settings(self.mapping_file, self.ranges)
            self.mapping_notice.set("Ranges applied and saved. Values outside the movement range are clamped.")
        except OSError:
            self.mapping_notice.set("Ranges applied for this session; settings could not be saved.")
        if self.sample:
            self.process_sample(self.sample)

    def refresh_poses(self, selected_id=None):
        self.pose_list.delete(0, tk.END)
        for index, pose in enumerate(self.poses):
            marker = "● " if pose["id"] in self.pose_tracker.active else "○ "
            self.pose_list.insert(tk.END, marker + pose["name"])
            if pose["id"] == selected_id:
                self.pose_list.selection_set(index)

    def select_pose(self, _event=None):
        selection = self.pose_list.curselection()
        if selection and selection[0] < len(self.poses):
            self.cancel_training()
            pose = self.poses[selection[0]]
            for key, var in self.pose_vars.items(): var.set(str(pose[key]))
            self.pose_captured = True
            self.pose_examples = [dict(example) for example in pose.get("examples", [])]
            roll_width = (pose["roll_max"] - pose["roll_min"]) / 2
            pitch_width = (pose["pitch_max"] - pose["pitch_min"]) / 2
            if self.pose_examples:
                roll_width = pitch_width = pose["tolerance"]
            tolerance = next((label for label, size in TOLERANCES.items()
                              if abs(roll_width - size) < 1e-6 and abs(pitch_width - size) < 1e-6), "Custom")
            self.pose_tolerance.set(tolerance)
            self.show_pose_center()
            self.pose_notice.set("Editing saved position. Record another example to improve it.")

    def new_pose(self):
        self.cancel_training()
        self.pose_list.selection_clear(0, tk.END)
        used = {p["note"] for p in self.poses}
        next_note = next((n for n in range(64, 128) if n not in used), 64)
        for key, val in {"name":"", "roll_min":"", "roll_max":"", "pitch_min":"",
                         "pitch_max":"", "button":"Pressed", "osc":"", "note":str(next_note)}.items():
            self.pose_vars[key].set(val)
        self.pose_captured = False
        self.pose_examples = []
        self.pose_tolerance.set(DEFAULT_TOLERANCE)
        self.pose_capture_text.set("No examples yet")
        self.pose_notice.set("Record examples, name the position, then save.")

    def show_pose_center(self):
        if self.pose_examples:
            last = self.pose_examples[-1]
            self.pose_capture_text.set(f"{len(self.pose_examples)} example(s) · last: {last['roll']:+.1f}° / {last['pitch']:+.1f}°")
            return
        if not self.pose_captured:
            self.pose_capture_text.set("No examples yet")
            return
        try:
            roll = (float(self.pose_vars["roll_min"].get()) + float(self.pose_vars["roll_max"].get())) / 2
            pitch = (float(self.pose_vars["pitch_min"].get()) + float(self.pose_vars["pitch_max"].get())) / 2
            if not math.isfinite(roll) or not math.isfinite(pitch): raise ValueError
            self.pose_capture_text.set(f"Manual angles: {roll:+.1f}° / {pitch:+.1f}°")
        except ValueError:
            self.pose_capture_text.set("Enter valid angles before saving")

    def capture_pose(self):
        self.begin_training(replace=False)

    def calibrate_position(self):
        selection = self.pose_list.curselection()
        if not selection or selection[0] >= len(self.poses):
            self.pose_notice.set("Select a saved position, such as Down, then calibrate it.")
            return
        self.begin_training(replace=True, target=self.poses[selection[0]]["id"])

    def begin_training(self, replace=False, target=None):
        if not self.connected or not self.sample or not self.sample["imu"]:
            self.pose_notice.set("Connect your glove before recording an example.")
            return
        if self.training_phase != "idle":
            self.pose_notice.set("Already recording; hold the position still.")
            return
        if not replace and len(self.pose_examples) >= 100:
            self.pose_notice.set("This position already has 100 examples.")
            return
        self.training_generation += 1
        generation = self.training_generation
        self.training_phase = "countdown"
        self.training_replaces = replace
        self.training_target = target
        self.training_samples = []
        if replace:
            self.pose_notice.set("Hold the selected position still during the recording.")
        self.training_countdown(generation, 3)

    def cancel_training(self):
        self.training_generation += 1
        self.training_phase = "idle"
        self.training_samples = []
        self.training_replaces = False
        self.training_target = None

    def training_countdown(self, generation, seconds):
        if generation != self.training_generation: return
        if not self.connected:
            self.cancel_training()
            self.pose_notice.set("Glove disconnected. Reconnect and try again.")
            return
        if seconds:
            self.pose_capture_text.set(f"Get into position… {seconds}")
            self.root.after(1000, lambda: self.training_countdown(generation, seconds - 1))
        else:
            self.training_phase = "recording"
            self.training_samples = []
            self.pose_capture_text.set("Recording… hold still")
            self.root.after(1200, lambda: self.finish_training(generation))

    def finish_training(self, generation):
        if generation != self.training_generation: return
        replace, target = self.training_replaces, self.training_target
        self.training_phase = "idle"
        self.training_replaces = False
        self.training_target = None
        try:
            example = summarize_training(self.training_samples)
        except ValueError as e:
            self.show_pose_center()
            self.pose_notice.set(str(e))
            return
        if replace:
            selected = self.pose_list.curselection()
            if not selected or selected[0] >= len(self.poses) or self.poses[selected[0]]["id"] != target:
                self.show_pose_center()
                self.pose_notice.set("Selection changed. Select the position and try again.")
                return
            self.pose_examples = []
        if self.pose_tolerance.get() == "Custom": self.pose_tolerance.set(DEFAULT_TOLERANCE)
        self.pose_examples.append(example)
        for key, value in captured_bounds(example["roll"], example["pitch"], TOLERANCES[self.pose_tolerance.get()]).items():
            self.pose_vars[key].set(f"{value:.2f}")
        self.pose_captured = True
        self.show_pose_center()
        if replace:
            if self.save_pose():
                self.pose_notice.set("Position calibrated and saved. Move away and back to test it.")
        else:
            self.pose_notice.set("Example added. Record a few variations, then name and save this position.")

    def undo_example(self):
        if self.training_phase != "idle":
            self.cancel_training()
            self.show_pose_center()
            self.pose_notice.set("Recording cancelled.")
            return
        if not self.pose_examples:
            self.pose_notice.set("There are no recorded examples to undo.")
            return
        self.pose_examples.pop()
        if self.pose_examples:
            last = self.pose_examples[-1]
            for key, value in captured_bounds(last["roll"], last["pitch"], TOLERANCES.get(self.pose_tolerance.get(), 20.0)).items():
                self.pose_vars[key].set(f"{value:.2f}")
            self.show_pose_center()
        else:
            self.pose_captured = False
            self.pose_capture_text.set("No examples yet")
        self.pose_notice.set("Last example removed. Save to apply the change.")

    def change_tolerance(self, _event=None):
        if not self.pose_captured or self.pose_tolerance.get() not in TOLERANCES:
            return
        try:
            roll = (float(self.pose_vars["roll_min"].get()) + float(self.pose_vars["roll_max"].get())) / 2
            pitch = (float(self.pose_vars["pitch_min"].get()) + float(self.pose_vars["pitch_max"].get())) / 2
            bounds = captured_bounds(roll, pitch, TOLERANCES[self.pose_tolerance.get()])
            for key, value in bounds.items(): self.pose_vars[key].set(f"{value:.2f}")
            self.show_pose_center()
            self.pose_notice.set("Tolerance updated. Save the position to apply it.")
        except ValueError:
            self.pose_notice.set("Enter valid angles or record the position again.")

    def open_pose_details(self):
        if self.pose_details_window and self.pose_details_window.winfo_exists():
            self.pose_details_window.lift()
            return
        win = tk.Toplevel(self.root)
        self.pose_details_window = win
        win.title("Fine-tune position")
        win.configure(bg=INK)
        panel = ttk.Frame(win, padding=18); panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Fine-tune angles", style="Title.TLabel").grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(panel, text="Exact ranges replace recorded examples when you choose Done.", style="Dim.TLabel").grid(row=1, column=0, columnspan=4, sticky="w", pady=(4,12))
        edits = {key: tk.StringVar(value=self.pose_vars[key].get()) for key in ("roll_min", "roll_max", "pitch_min", "pitch_max")}
        for col, (label, key) in enumerate((("ROLL MIN", "roll_min"), ("ROLL MAX", "roll_max"), ("PITCH MIN", "pitch_min"), ("PITCH MAX", "pitch_max"))):
            ttk.Label(panel, text=label, style="Dim.TLabel").grid(row=2, column=col, sticky="w", padx=(0,8))
            ttk.Entry(panel, textvariable=edits[key], width=12).grid(row=3, column=col, padx=(0,8), pady=(3,10))
        warning = tk.StringVar(value="")
        ttk.Label(panel, textvariable=warning, style="Dim.TLabel").grid(row=5, column=0, columnspan=4, sticky="w")
        def done():
            try:
                nums = {key: float(edits[key].get()) for key in edits}
                if (not all(math.isfinite(n) and abs(n) <= 360 for n in nums.values()) or
                    nums["roll_min"] > nums["roll_max"] or nums["pitch_min"] > nums["pitch_max"]):
                    raise ValueError
            except ValueError:
                warning.set("Enter valid limits from -360° to 360°; minimum must be no greater than maximum.")
                return
            self.pose_captured = True
            self.pose_examples = []
            for key, val in nums.items(): self.pose_vars[key].set(str(val))
            self.pose_tolerance.set("Custom")
            self.show_pose_center()
            self.pose_notice.set("Angles updated. Save the position to apply them.")
            win.destroy()
        ttk.Button(panel, text="Done", command=done).grid(row=4, column=0, sticky="w", pady=(4, 8))

    def save_poses_file(self):
        try:
            write_settings(self.pose_file, self.poses)
            return True
        except OSError:
            return False

    def save_pose(self):
        selection = self.pose_list.curselection()
        old = self.poses[selection[0]] if selection and selection[0] < len(self.poses) else None
        raw = {key: var.get().strip() for key, var in self.pose_vars.items()}
        raw["id"] = old["id"] if old else uuid.uuid4().hex
        try:
            if self.training_phase != "idle":
                raise ValueError("Wait for the example recording to finish.")
            if not self.pose_captured:
                raise ValueError("Record an example first, or enter angles in Fine-tune angles.")
            if self.pose_examples:
                raw["examples"] = [dict(x) for x in self.pose_examples]
                raw["tolerance"] = TOLERANCES.get(self.pose_tolerance.get(), 20.0)
            if not raw["osc"] and raw["name"]:
                raw["osc"] = automatic_osc_address(raw["name"], {p["osc"] for p in self.poses if p["id"] != raw["id"]})
            pose = validate_pose(raw)
            if pose["osc"] in ("/pulse/roll", "/pulse/pitch", "/pulse/button"):
                raise ValueError("Choose an OSC address that isn't used by the live controls.")
            if any(p["osc"] == pose["osc"] and p["id"] != pose["id"] for p in self.poses):
                raise ValueError("Each position needs its own OSC address.")
        except ValueError as e:
            self.pose_notice.set(str(e))
            return False
        if old:
            self.deactivate_pose(old)
            self.poses[selection[0]] = pose
        else:
            self.poses.append(pose)
        self.pose_vars["osc"].set(pose["osc"])
        saved = self.save_poses_file()
        self.refresh_poses(pose["id"])
        self.pose_notice.set("Position saved. OSC sends 1 on entry and 0 on exit." if saved else "Position active for this session; file could not be saved.")
        if self.connected and self.sample: self.process_sample(self.sample)
        return saved

    def delete_pose(self):
        selection = self.pose_list.curselection()
        if not selection:
            self.pose_notice.set("Select a position to delete.")
            return
        pose = self.poses.pop(selection[0])
        self.deactivate_pose(pose)
        saved = self.save_poses_file()
        self.refresh_poses()
        self.new_pose()
        self.pose_notice.set("Position deleted." if saved else "Position removed for this session; file could not be saved.")

    def deactivate_pose(self, pose):
        key = pose["id"]
        if key in self.pose_osc_sent and self.osc:
            try: self.osc.send_message(pose["osc"], 0)
            except Exception: pass
        self.pose_osc_sent.discard(key)
        self.midi_source_off("pose:" + key)
        self.pose_midi_sent.discard(key)
        self.pose_tracker.active.discard(key)

    def change_osc(self):
        if not self.osc_enabled.get():
            for pose in self.poses:
                if pose["id"] in self.pose_osc_sent and self.osc:
                    try: self.osc.send_message(pose["osc"], 0)
                    except Exception: pass
            self.pose_osc_sent.clear()
            if self.osc:
                try: self.osc.send_message("/pulse/button", 0)
                except Exception: pass
            self.osc_status.set("OSC is off")
        else:
            self.commit_osc_destination()

    def commit_osc_destination(self, _event=None):
        try:
            destination = (self.host.get().strip(), int(self.port.get()))
            if not destination[0] or not 1 <= destination[1] <= 65535:
                raise ValueError
        except ValueError:
            self.osc_status.set("Enter a host and a port between 1 and 65535.")
            return
        self.osc_target = destination
        self.osc_status.set(f"OSC → {destination[0]}:{destination[1]}" if self.osc_enabled.get() else "OSC is off")

    def sync_poses(self, roll, pitch, sample):
        entered, exited = self.pose_tracker.update(self.poses, roll, pitch, sample["button"], sample["imu"], ignore_button=not self.button_connected.get())
        for pose in self.poses:
            key = pose["id"]
            active = key in self.pose_tracker.active
            if key in exited:
                if key in self.pose_osc_sent and self.osc:
                    self.osc.send_message(pose["osc"], 0)
                self.pose_osc_sent.discard(key)
                self.midi_source_off("pose:" + key)
                self.pose_midi_sent.discard(key)
            if active and self.osc_enabled.get() and self.osc and key not in self.pose_osc_sent:
                self.osc.send_message(pose["osc"], 1)
                self.pose_osc_sent.add(key)
            if active and self.midi_enabled.get() and self.midi_port and key not in self.pose_midi_sent:
                self.midi_source_on("pose:" + key, pose["note"])
                self.pose_midi_sent.add(key)
        if entered or exited:
            current = self.pose_list.curselection()
            selected_id = self.poses[current[0]]["id"] if current and current[0] < len(self.poses) else None
            self.refresh_poses(selected_id)
        names = [p["name"] for p in self.poses if p["id"] in self.pose_tracker.active]
        self.pose_active_text.set("Active: " + ", ".join(names) if names else "No active position")

    def change_button_connected(self):
        connected = self.button_connected.get()
        self.pose_button_select.configure(state="readonly" if connected else "disabled")
        self.button_label.set("Button must be" if connected else "Button ignored (not connected)")
        self.button_hint.set("Or hold glove button for 3 seconds" if connected else "Use the on-screen button to set zero")
        self.button_text.set(("PRESSED" if self.last_button else "RELEASED") if connected else "NOT CONNECTED")
        try:
            write_settings(self.preferences_file, {"button_connected": connected})
        except OSError:
            self.detail.set("Button setting is active for this session but could not be saved")
        if self.connected and self.sample:
            self.process_sample(self.sample)

    def connect(self):
        index = self.device_select.current()
        if index < 0 or index >= len(self.devices):
            self.worker.run(self.worker.enable_auto())
            return
        self.worker.run(self.worker.connect_selected(self.devices[index].address))

    @staticmethod
    def preferred_midi_output(options):
        if sys.platform == "darwin" and "Create PULSE virtual output" in options:
            return "Create PULSE virtual output"
        if sys.platform == "win32":
            for term in ("pulse glove", "loopmidi", "default basic app loopback", "default app loopback (a)"):
                found = next((name for name in options if term in name.lower()), None)
                if found:
                    return found
        return None

    def zero(self):
        if self.connected and self.sample and self.sample["imu"]:
            if self.training_phase != "idle":
                self.cancel_training()
                self.show_pose_center()
                self.pose_notice.set("Zero set; record the example again from the new reference.")
            self.offset_roll, self.offset_pitch = self.sample["roll"], self.sample["pitch"]
            try:
                write_settings(self.calibration_file, {"roll": self.offset_roll, "pitch": self.offset_pitch})
                self.detail.set("Current hand position set as zero and saved")
            except OSError:
                self.detail.set("Zero set for this session; calibration could not be saved")
        else:
            self.detail.set("Connect a working IMU before setting zero")

    def refresh_midi(self):
        try:
            ports = mido.get_output_names()
            options = (["Create PULSE virtual output"] if sys.platform == "darwin" else []) + ports
            self.midi_select["values"] = options
            if self.selected_midi.get() not in options:
                self.selected_midi.set(self.preferred_midi_output(options) or (options[0] if options else ""))
            if not options and sys.platform == "win32":
                self.detail.set("No MIDI output found. Create a loopMIDI port, then refresh.")
        except Exception as e:
            self.detail.set(f"Could not list MIDI ports: {e}")

    def midi_source_on(self, source, note):
        if not self.midi_port or source in self.midi_sources:
            return
        if note not in self.midi_sources.values():
            self.midi_port.send(mido.Message("note_on", note=note, velocity=100, channel=0))
        self.midi_sources[source] = note

    def midi_source_off(self, source):
        note = self.midi_sources.pop(source, None)
        if note is not None and note not in self.midi_sources.values() and self.midi_port:
            try: self.midi_port.send(mido.Message("note_off", note=note, velocity=0, channel=0))
            except Exception: pass

    def release_all_notes(self):
        for source in list(self.midi_sources): self.midi_source_off(source)
        self.pose_midi_sent.clear()

    def retry_midi(self):
        if self.auto_midi and self.midi_port is None:
            self.refresh_midi()
            preferred = self.preferred_midi_output(list(self.midi_select["values"]))
            if preferred:
                self.selected_midi.set(preferred)
                self.midi_enabled.set(True)
                self.change_midi(manual=False)
        self.root.after(5000, self.retry_midi)

    def change_midi(self, manual=True):
        if manual:
            self.auto_midi = self.midi_enabled.get()
        self.release_all_notes()
        if self.midi_port:
            self.midi_port.close()
            self.midi_port = None
        self.last_cc = (None, None)
        self.midi_status.set("MIDI is off")
        if self.midi_enabled.get():
            try:
                name = self.selected_midi.get()
                if not name:
                    raise RuntimeError("Select a MIDI output first")
                self.midi_port = (mido.open_output("PULSE Glove", virtual=True)
                                  if name == "Create PULSE virtual output" else mido.open_output(name))
                self.detail.set(f"MIDI output: {name}")
                self.midi_status.set("MIDI ready: PULSE Glove" if name == "Create PULSE virtual output" else f"MIDI ready: {name}")
                if self.last_button and self.connected:
                    self.midi_source_on("button", 60)
            except Exception as e:
                if self.midi_port:
                    try: self.midi_port.close()
                    except Exception: pass
                    self.midi_port = None
                self.midi_enabled.set(False)
                self.midi_status.set(f"MIDI unavailable: {e}")
                self.detail.set(f"MIDI error: {e}")

    def process_sample(self, sample):
        self.sample = sample
        if self.calibration_hold.update(sample["button"], sample["imu"], self.connected, time.monotonic()):
            self.zero()
        roll = sample["roll"] - self.offset_roll
        roll = (roll + 180) % 360 - 180
        pitch = sample["pitch"] - self.offset_pitch
        if self.training_phase == "recording" and sample["imu"]:
            self.training_samples.append((roll, pitch))
        self.roll_text.set(f"{roll:+.1f}°" if sample["imu"] else "IMU error")
        self.pitch_text.set(f"{pitch:+.1f}°" if sample["imu"] else "IMU error")
        self.button_text.set(("PRESSED" if sample["button"] else "RELEASED") if self.button_connected.get() else "NOT CONNECTED")
        outputs = {axis: mapped_outputs(angle, self.ranges[axis])
                   for axis, angle in (("roll", roll), ("pitch", pitch))}
        if sample["imu"]:
            for axis, (osc_value, midi_value) in outputs.items():
                self.output_text[axis].set(f"OSC {osc_value:.2f}  ·  MIDI {midi_value}")
        if self.osc_enabled.get():
            try:
                destination = self.osc_target
                if destination != self.osc_address:
                    # Release active triggers at the old destination before switching.
                    self.change_osc_destination()
                    self.osc = SimpleUDPClient(*destination)
                    self.osc_address = destination
                if sample["imu"]:
                    self.osc.send_message("/pulse/roll", float(outputs["roll"][0]))
                    self.osc.send_message("/pulse/pitch", float(outputs["pitch"][0]))
                self.osc.send_message("/pulse/button", int(sample["button"]))
            except Exception as e:
                self.change_osc_destination()
                self.osc_enabled.set(False)
                self.osc_status.set(f"OSC unavailable: {e}")
                self.detail.set(f"OSC error: {e}")
        if self.midi_enabled.get() and self.midi_port:
            try:
                if sample["imu"]:
                    values = (outputs["roll"][1], outputs["pitch"][1])
                    for i, value in enumerate(values):
                        if value != self.last_cc[i]:
                            self.midi_port.send(mido.Message("control_change", control=i+1, value=value, channel=0))
                    self.last_cc = values
                if sample["button"]: self.midi_source_on("button", 60)
                else: self.midi_source_off("button")
            except Exception as e:
                self.release_all_notes()
                if self.midi_port:
                    try: self.midi_port.close()
                    except Exception: pass
                    self.midi_port = None
                self.midi_enabled.set(False)
                self.midi_status.set(f"MIDI unavailable: {e}")
                self.detail.set(f"MIDI error: {e}")
        try:
            self.sync_poses(roll, pitch, sample)
        except Exception as e:
            self.release_all_notes()
            if self.midi_port:
                try: self.midi_port.close()
                except Exception: pass
                self.midi_port = None
            self.change_osc_destination()
            self.midi_enabled.set(False)
            self.osc_enabled.set(False)
            self.midi_status.set(f"MIDI unavailable: {e}")
            self.osc_status.set(f"OSC unavailable: {e}")
            self.detail.set(f"Output error: {e}")
        self.last_button = sample["button"]

    def change_osc_destination(self):
        for pose in self.poses:
            if pose["id"] in self.pose_osc_sent and self.osc:
                try: self.osc.send_message(pose["osc"], 0)
                except Exception: pass
        self.pose_osc_sent.clear()

    def poll(self):
        try:
            for _ in range(200):
                kind, value = self.events.get_nowait()
                if kind == "sample": self.process_sample(value)
                elif kind == "status": self.status.set(value)
                elif kind == "devices":
                    self.devices = value
                    self.device_select["values"] = [f"{d.name or 'PULSE Glove'}  ·  {d.address}" for d in value]
                    if value:
                        self.device_select.current(0)
                        self.status.set(f"Found {len(value)} glove(s)")
                    else: self.status.set("No glove found — check power and scan again")
                elif kind == "connected":
                    self.connected = True
                    self.status.set("Connected")
                    self.detail.set(f"Receiving data from {value}")
                elif kind == "battery":
                    self.battery_text.set(f"Battery: ~{value[1]}%  ·  {value[0] / 1000:.2f} V" if value else "Battery: unavailable")
                elif kind == "disconnected":
                    self.calibration_hold.reset()
                    self.battery_text.set("Battery: —")
                    was_training = self.training_phase != "idle"
                    self.cancel_training()
                    if was_training:
                        self.show_pose_center()
                        self.pose_notice.set("Glove disconnected. Reconnect and record again.")
                    self.release_all_notes()
                    self.change_osc_destination()
                    self.pose_tracker.clear()
                    self.pose_active_text.set("No active position")
                    self.refresh_poses()
                    if self.osc_enabled.get() and self.osc:
                        try: self.osc.send_message("/pulse/button", 0)
                        except Exception: pass
                    self.connected = False
                    self.sample = None
                    self.last_button = False
                    self.button_text.set("RELEASED" if self.button_connected.get() else "NOT CONNECTED")
                    self.status.set("Disconnected")
                    self.detail.set("Scan and reconnect when ready")
                elif kind == "error":
                    self.status.set("Attention needed")
                    self.detail.set(value)
        except queue.Empty:
            pass
        self.root.after(20, self.poll)

    def close(self):
        self.cancel_training()
        self.release_all_notes()
        self.change_osc_destination()
        if self.osc:
            try: self.osc.send_message("/pulse/button", 0)
            except Exception: pass
        if self.midi_port: self.midi_port.close()
        self.worker.run(self.worker.disconnect())
        self.root.destroy()


if __name__ == "__main__":
    register_fonts()
    root = tk.Tk()
    PulseApp(root)
    root.mainloop()
