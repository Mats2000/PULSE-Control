"""PULSE Control: XIAO nRF52840 Sense BLE to OSC/MIDI prototype."""
import asyncio
import ctypes
import json
import math
import os
import queue
import struct
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk

from bleak import BleakClient, BleakScanner
import mido
from pythonosc.udp_client import SimpleUDPClient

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



# A centered glove is 50; ±90° reaches the ends. Values are clamped.
def motion_outputs(roll, pitch, reverse_pitch=False):
    def axis(value):
        return max(0.0, min(100.0, (value + 90.0) * (100.0 / 180.0)))
    return axis(roll), axis(-pitch if reverse_pitch else pitch)


DEFAULT_OUTPUT_RANGES = {
    axis: {"osc_min": 0.0, "osc_max": 100.0, "midi_min": 0, "midi_max": 127}
    for axis in ("roll", "pitch")
}
OUTPUT_RANGE_FIELDS = ("osc_min", "osc_max", "midi_min", "midi_max")


def validate_output_ranges(values):
    result = {}
    for axis in ("roll", "pitch"):
        try:
            numbers = {key: float(values[axis][key]) for key in OUTPUT_RANGE_FIELDS}
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{axis.title()}: enter a number in every field.") from None
        if not all(math.isfinite(v) and abs(v) <= 1e9 for v in numbers.values()):
            raise ValueError(f"{axis.title()}: values must be finite and at most 1 billion.")
        for key in ("midi_min", "midi_max"):
            if not 0 <= numbers[key] <= 127 or not numbers[key].is_integer():
                raise ValueError(f"{axis.title()}: MIDI values must be whole numbers from 0 to 127.")
            numbers[key] = int(numbers[key])
        result[axis] = numbers
    return result


def scale_output(normalized, low, high):
    return low + (high - low) * normalized / 100.0


class PulseApp:
    def __init__(self, root):
        self.root = root
        root.title("PULSE Control — SENTIA Instruments")
        root.geometry("940x670")
        root.minsize(860, 620)
        root.configure(bg=INK)
        self.events = queue.Queue()
        self.worker = GloveWorker(self.events)
        self.devices = []
        self.connected = False
        self.sample = None
        self.calibration_file = settings_path("pulse_calibration.json")
        self.settings_file = settings_path("pulse_continuous_settings.json")
        self.ranges_file = settings_path("pulse_continuous_ranges.json")
        self.output_ranges = {axis: values.copy() for axis, values in DEFAULT_OUTPUT_RANGES.items()}
        try:
            if self.ranges_file.exists():
                self.output_ranges = validate_output_ranges(json.loads(self.ranges_file.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            pass
        self.ranges_window = None
        self.offset_roll = self.offset_pitch = 0.0
        try:
            data = json.loads(self.calibration_file.read_text(encoding="utf-8"))
            roll, pitch = float(data["roll"]), float(data["pitch"])
            if all(math.isfinite(v) and abs(v) <= 360 for v in (roll, pitch)):
                self.offset_roll, self.offset_pitch = roll, pitch
        except (OSError, ValueError, TypeError, KeyError):
            pass
        reverse_pitch = False
        try:
            data = json.loads(self.settings_file.read_text(encoding="utf-8"))
            reverse_pitch = data.get("reverse_pitch") is True
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        self.reverse_pitch = tk.BooleanVar(value=reverse_pitch)
        self.calibration_hold = CalibrationHold()
        self.last_button = False
        self.midi_port = None
        self.button_note_on = False
        self.last_cc = (None, None)
        self.auto_midi = True
        self.osc = None
        self.osc_address = None
        self.osc_target = ("127.0.0.1", 9000)
        self.osc_enabled = tk.BooleanVar(value=True)
        self.midi_enabled = tk.BooleanVar(value=False)
        self.host = tk.StringVar(value="127.0.0.1")
        self.port = tk.StringVar(value="9000")
        self.selected_device = tk.StringVar()
        self.selected_midi = tk.StringVar()
        self.status = tk.StringVar(value="Scanning for PULSE gloves…")
        self.detail = tk.StringVar(value="Connect your glove to begin")
        self.battery_text = tk.StringVar(value="Battery: —")
        self.osc_status = tk.StringVar(value="OSC → 127.0.0.1:9000")
        self.midi_status = tk.StringVar(value="MIDI is off")
        self.roll_text = tk.StringVar(value="—")
        self.pitch_text = tk.StringVar(value="—")
        self.button_text = tk.StringVar(value="—")
        self.roll_degrees = tk.StringVar(value="/pulse/roll")
        self.pitch_degrees = tk.StringVar(value="/pulse/pitch")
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
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background=INK)
        style.configure("TLabel", background=INK, foreground=LIGHT, font=("Sora", 11))
        style.configure("Dim.TLabel", background=INK, foreground=MUTED, font=("Sora", 10))
        style.configure("Title.TLabel", background=INK, foreground=LIGHT, font=("Exo 2.0", 27, "bold"))
        style.configure("Metric.TLabel", background=INK, foreground=LIGHT, font=("Exo 2.0", 35, "bold"))
        style.configure("TButton", font=("Sora", 10), padding=(11, 7), background=SURFACE, foreground=LIGHT, bordercolor=LINE, relief="solid")
        style.map("TButton", background=[("active", "#35415e")], foreground=[("disabled", MUTED)])
        style.configure("TCheckbutton", background=INK, foreground=LIGHT, font=("Sora", 10))
        style.map("TCheckbutton", background=[("active", INK)], foreground=[("active", LIGHT)])
        style.configure("TEntry", padding=5, fieldbackground=INPUT, foreground=LIGHT, insertcolor=LIGHT, bordercolor=LINE)
        style.configure("TCombobox", padding=4, fieldbackground=INPUT, foreground=LIGHT, background=SURFACE, arrowcolor=LIGHT, bordercolor=LINE)
        style.map("TCombobox", fieldbackground=[("readonly", INPUT)], foreground=[("readonly", LIGHT)], selectbackground=[("readonly", INPUT)], selectforeground=[("readonly", LIGHT)])
        style.configure("TSeparator", background=LINE)

    def section(self, parent):
        ttk.Separator(parent).pack(fill="x", pady=(12, 8))
        frame = ttk.Frame(parent)
        frame.pack(fill="x")
        return frame

    def _build(self):
        main = ttk.Frame(self.root, padding=(24, 16))
        main.pack(fill="both", expand=True)
        header = ttk.Frame(main); header.pack(fill="x")
        left = ttk.Frame(header); left.pack(side="left")
        ttk.Label(left, text="PULSE Control", style="Title.TLabel").pack(anchor="w")
        ttk.Label(left, text="Powered by SENTIA Instruments", style="Dim.TLabel").pack(anchor="w")
        brand = ttk.Frame(header); brand.pack(side="right")
        try:
            self.logo = tk.PhotoImage(file=str(app_resource("sentia_logo.png")))
            ttk.Label(brand, image=self.logo).pack(anchor="e")
        except tk.TclError:
            ttk.Label(brand, text="SENTIA INSTRUMENTS").pack(anchor="e")
        ttk.Label(brand, textvariable=self.status, style="Dim.TLabel").pack(anchor="e")

        glove = self.section(main)
        ttk.Label(glove, text="YOUR GLOVE", style="Dim.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 7))
        self.device_select = ttk.Combobox(glove, textvariable=self.selected_device, state="readonly", width=38)
        self.device_select.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ttk.Button(glove, text="Refresh", command=lambda: self.worker.run(self.worker.scan())).grid(row=1, column=1, padx=3)
        ttk.Button(glove, text="Connect", command=self.connect).grid(row=1, column=2, padx=3)
        ttk.Button(glove, text="Disconnect", command=lambda: self.worker.run(self.worker.disconnect())).grid(row=1, column=3, padx=3)
        ttk.Label(glove, textvariable=self.detail, style="Dim.TLabel").grid(row=2, column=0, columnspan=3, sticky="w", pady=(7, 0))
        ttk.Label(glove, textvariable=self.battery_text, style="Dim.TLabel").grid(row=2, column=3, sticky="e", pady=(7, 0))
        glove.columnconfigure(0, weight=1)

        live = self.section(main)
        ttk.Label(live, text="LIVE OUTPUT", style="Dim.TLabel").grid(row=0, column=0, columnspan=3, sticky="w")
        for col, (name, value, address) in enumerate((("ROLL", self.roll_text, self.roll_degrees), ("PITCH", self.pitch_text, self.pitch_degrees), ("BUTTON", self.button_text, None))):
            ttk.Label(live, text=name, style="Dim.TLabel").grid(row=1, column=col, sticky="w", pady=(9, 0))
            ttk.Label(live, textvariable=value, style="Metric.TLabel").grid(row=2, column=col, sticky="w")
            if address is not None:
                ttk.Label(live, textvariable=address, style="Dim.TLabel").grid(row=3, column=col, sticky="w")
            else:
                ttk.Label(live, text="/pulse/button", style="Dim.TLabel").grid(row=3, column=col, sticky="w")
            live.columnconfigure(col, weight=1)
        ttk.Label(live, text="OSC values  ·  Default roll / pitch: 0–100  ·  Button: 0 or 1", style="Dim.TLabel").grid(row=4, column=0, columnspan=3, sticky="w", pady=(9, 0))
        ttk.Button(live, text="Set current hand as zero", command=self.zero).grid(row=5, column=0, sticky="w", pady=(12, 0))
        ttk.Label(live, text="Or hold the glove button for 3 seconds", style="Dim.TLabel").grid(row=5, column=1, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Checkbutton(live, text="Reverse pitch direction", variable=self.reverse_pitch, command=self.change_pitch_direction).grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 0))
        ttk.Label(live, text="Use this if tilting down increases pitch.", style="Dim.TLabel").grid(row=6, column=1, columnspan=2, sticky="w", pady=(10, 0))

        outputs = self.section(main)
        ttk.Label(outputs, text="OUTPUTS", style="Dim.TLabel").grid(row=0, column=0, columnspan=6, sticky="w", pady=(0, 8))
        ttk.Checkbutton(outputs, text="OSC", variable=self.osc_enabled, command=self.change_osc).grid(row=1, column=0, sticky="w", padx=(0, 14))
        ttk.Label(outputs, text="Host").grid(row=1, column=1, sticky="e", padx=(0, 5))
        host = ttk.Entry(outputs, textvariable=self.host, width=18); host.grid(row=1, column=2, sticky="w", padx=(0, 10))
        ttk.Label(outputs, text="Port").grid(row=1, column=3, padx=(0, 5))
        port = ttk.Entry(outputs, textvariable=self.port, width=8); port.grid(row=1, column=4, sticky="w")
        for entry in (host, port):
            entry.bind("<FocusOut>", self.commit_osc_destination)
            entry.bind("<Return>", self.commit_osc_destination)
        ttk.Label(outputs, textvariable=self.osc_status, style="Dim.TLabel").grid(row=2, column=1, columnspan=5, sticky="w", pady=(5, 12))
        ttk.Checkbutton(outputs, text="MIDI", variable=self.midi_enabled, command=self.change_midi).grid(row=3, column=0, sticky="w")
        self.midi_select = ttk.Combobox(outputs, textvariable=self.selected_midi, state="readonly", width=36)
        self.midi_select.grid(row=3, column=1, columnspan=4, sticky="ew", padx=(0, 8))
        self.midi_select.bind("<<ComboboxSelected>>", lambda _: self.change_midi())
        ttk.Button(outputs, text="Refresh", command=self.refresh_midi).grid(row=3, column=5)
        ttk.Label(outputs, textvariable=self.midi_status, style="Dim.TLabel").grid(row=4, column=1, columnspan=5, sticky="w", pady=(5, 0))
        ttk.Button(outputs, text="Output ranges…", command=self.open_ranges).grid(row=5, column=1, columnspan=3, sticky="w", pady=(10, 0))
        outputs.columnconfigure(2, weight=1)

    def connect(self):
        index = self.device_select.current()
        if index < 0 or index >= len(self.devices):
            self.worker.run(self.worker.enable_auto())
        else:
            self.worker.run(self.worker.connect_selected(self.devices[index].address))

    def zero(self, refresh=True):
        if not (self.connected and self.sample and self.sample["imu"]):
            self.detail.set("Connect a working IMU before setting zero")
            return
        self.offset_roll, self.offset_pitch = self.sample["roll"], self.sample["pitch"]
        try:
            write_settings(self.calibration_file, {"roll": self.offset_roll, "pitch": self.offset_pitch})
            self.detail.set("Zero saved — hand centered")
        except OSError:
            self.detail.set("Zero set for this session; calibration could not be saved")
        if refresh:
            self.process_sample(self.sample, check_hold=False)

    def change_pitch_direction(self):
        try:
            write_settings(self.settings_file, {"reverse_pitch": self.reverse_pitch.get()})
        except OSError:
            self.detail.set("Pitch direction is set for this session but could not be saved")
        if self.connected and self.sample:
            self.process_sample(self.sample, check_hold=False)

    def open_ranges(self):
        if self.ranges_window and self.ranges_window.winfo_exists():
            self.ranges_window.lift()
            return
        win = tk.Toplevel(self.root)
        self.ranges_window = win
        win.title("Output ranges")
        win.configure(bg=INK)
        panel = ttk.Frame(win, padding=18); panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="Output ranges", style="Title.TLabel").grid(row=0, column=0, columnspan=5, sticky="w")
        ttk.Label(panel, text="Defaults: OSC 0–100, MIDI 0–127. Reverse endpoints to invert.", style="Dim.TLabel").grid(row=1, column=0, columnspan=5, sticky="w", pady=(4, 12))
        for col, label in enumerate(("AXIS", "OSC FROM", "OSC TO", "MIDI FROM", "MIDI TO")):
            ttk.Label(panel, text=label, style="Dim.TLabel").grid(row=2, column=col, sticky="w", padx=(0, 8))
        edits = {axis: {key: tk.StringVar(value=str(self.output_ranges[axis][key])) for key in OUTPUT_RANGE_FIELDS} for axis in ("roll", "pitch")}
        for row, axis in enumerate(("roll", "pitch"), start=3):
            ttk.Label(panel, text=axis.title()).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=5)
            for col, key in enumerate(OUTPUT_RANGE_FIELDS, start=1):
                ttk.Entry(panel, textvariable=edits[axis][key], width=11).grid(row=row, column=col, padx=(0, 8), pady=5)
        notice = tk.StringVar(value="")
        ttk.Label(panel, textvariable=notice, style="Dim.TLabel").grid(row=6, column=0, columnspan=5, sticky="w", pady=(8, 0))
        def apply():
            try:
                values = validate_output_ranges({axis: {key: var.get() for key, var in fields.items()} for axis, fields in edits.items()})
            except ValueError as e:
                notice.set(str(e))
                return
            self.output_ranges = values
            self.last_cc = (None, None)
            try:
                write_settings(self.ranges_file, values)
            except OSError:
                notice.set("Ranges applied for this session; could not save.")
                if self.connected and self.sample: self.process_sample(self.sample, check_hold=False)
                return
            if self.connected and self.sample: self.process_sample(self.sample, check_hold=False)
            win.destroy()
        ttk.Button(panel, text="Apply", command=apply).grid(row=5, column=0, sticky="w", pady=(10, 0))

    def commit_osc_destination(self, _event=None):
        try:
            host, port = self.host.get().strip(), int(self.port.get())
            if not host or not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            self.osc_status.set("Enter a host and a port between 1 and 65535.")
            return
        self.osc_target = (host, port)
        self.osc_status.set(f"OSC → {host}:{port}" if self.osc_enabled.get() else "OSC is off")

    def change_osc(self):
        if self.osc_enabled.get():
            self.commit_osc_destination()
        else:
            self.send_osc_release()
            self.osc_status.set("OSC is off")

    def send_osc_release(self):
        if self.osc:
            try: self.osc.send_message("/pulse/button", 0)
            except Exception: pass

    @staticmethod
    def preferred_midi_output(options):
        if sys.platform == "darwin" and "Create PULSE virtual output" in options:
            return "Create PULSE virtual output"
        if sys.platform == "win32":
            for term in ("pulse glove", "loopmidi", "default basic app loopback", "default app loopback (a)"):
                found = next((name for name in options if term in name.lower()), None)
                if found: return found
        return None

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

    def release_midi_button(self):
        if self.button_note_on and self.midi_port:
            try: self.midi_port.send(mido.Message("note_off", note=60, velocity=0, channel=0))
            except Exception: pass
        self.button_note_on = False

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
        if manual: self.auto_midi = self.midi_enabled.get()
        self.release_midi_button()
        if self.midi_port:
            self.midi_port.close()
            self.midi_port = None
        self.last_cc = (None, None)
        self.midi_status.set("MIDI is off")
        if self.midi_enabled.get():
            try:
                name = self.selected_midi.get()
                if not name: raise RuntimeError("Select a MIDI output first")
                self.midi_port = (mido.open_output("PULSE Glove", virtual=True) if name == "Create PULSE virtual output" else mido.open_output(name))
                self.midi_status.set("MIDI ready: PULSE Glove" if name == "Create PULSE virtual output" else f"MIDI ready: {name}")
                if self.last_button and self.connected:
                    self.midi_port.send(mido.Message("note_on", note=60, velocity=100, channel=0))
                    self.button_note_on = True
            except Exception as e:
                if self.midi_port:
                    try: self.midi_port.close()
                    except Exception: pass
                    self.midi_port = None
                self.midi_enabled.set(False)
                self.midi_status.set(f"MIDI unavailable: {e}")
                self.detail.set(f"MIDI error: {e}")

    def process_sample(self, sample, check_hold=True):
        self.sample = sample
        if check_hold and self.calibration_hold.update(sample["button"], sample["imu"], self.connected, time.monotonic()):
            self.zero(refresh=False)
        roll = (sample["roll"] - self.offset_roll + 180) % 360 - 180
        pitch = sample["pitch"] - self.offset_pitch
        roll_fraction, pitch_fraction = motion_outputs(roll, pitch, self.reverse_pitch.get())
        roll_range, pitch_range = self.output_ranges["roll"], self.output_ranges["pitch"]
        roll_out = scale_output(roll_fraction, roll_range["osc_min"], roll_range["osc_max"])
        pitch_out = scale_output(pitch_fraction, pitch_range["osc_min"], pitch_range["osc_max"])
        self.roll_text.set(f"{roll_out:.1f}" if sample["imu"] else "—")
        self.pitch_text.set(f"{pitch_out:.1f}" if sample["imu"] else "—")
        self.roll_degrees.set(f"/pulse/roll  ·  {roll:+.1f}°" if sample["imu"] else "IMU error")
        self.pitch_degrees.set(f"/pulse/pitch  ·  {pitch:+.1f}°" if sample["imu"] else "IMU error")
        self.button_text.set("1" if sample["button"] else "0")
        if self.osc_enabled.get():
            try:
                if self.osc_target != self.osc_address:
                    self.send_osc_release()
                    self.osc = SimpleUDPClient(*self.osc_target)
                    self.osc_address = self.osc_target
                if sample["imu"]:
                    self.osc.send_message("/pulse/roll", float(roll_out))
                    self.osc.send_message("/pulse/pitch", float(pitch_out))
                self.osc.send_message("/pulse/button", int(sample["button"]))
            except Exception as e:
                self.osc_enabled.set(False)
                self.osc_status.set(f"OSC unavailable: {e}")
                self.detail.set(f"OSC error: {e}")
        if self.midi_enabled.get() and self.midi_port:
            try:
                if sample["imu"]:
                    values = (round(scale_output(roll_fraction, roll_range["midi_min"], roll_range["midi_max"])),
                              round(scale_output(pitch_fraction, pitch_range["midi_min"], pitch_range["midi_max"])))
                    for i, value in enumerate(values):
                        if value != self.last_cc[i]:
                            self.midi_port.send(mido.Message("control_change", control=i+1, value=value, channel=0))
                    self.last_cc = values
                if sample["button"] and not self.button_note_on:
                    self.midi_port.send(mido.Message("note_on", note=60, velocity=100, channel=0))
                    self.button_note_on = True
                elif not sample["button"]:
                    self.release_midi_button()
            except Exception as e:
                self.release_midi_button()
                if self.midi_port:
                    try: self.midi_port.close()
                    except Exception: pass
                    self.midi_port = None
                self.midi_enabled.set(False)
                self.midi_status.set(f"MIDI unavailable: {e}")
                self.detail.set(f"MIDI error: {e}")
        self.last_button = sample["button"]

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
                    self.battery_text.set(f"Battery: ~{value[1]}%  ·  {value[0]/1000:.2f} V" if value else "Battery: unavailable")
                elif kind == "disconnected":
                    self.calibration_hold.reset()
                    self.release_midi_button()
                    self.send_osc_release()
                    self.connected = False
                    self.sample = None
                    self.last_button = False
                    self.last_cc = (None, None)
                    self.roll_text.set("—"); self.pitch_text.set("—"); self.button_text.set("—")
                    self.roll_degrees.set("/pulse/roll"); self.pitch_degrees.set("/pulse/pitch")
                    self.battery_text.set("Battery: —")
                    self.status.set("Disconnected")
                    self.detail.set("Reconnecting…")
                elif kind == "error":
                    self.status.set("Attention needed")
                    self.detail.set(value)
        except queue.Empty:
            pass
        self.root.after(20, self.poll)

    def close(self):
        self.release_midi_button()
        self.send_osc_release()
        if self.midi_port: self.midi_port.close()
        self.worker.run(self.worker.disconnect())
        self.root.destroy()


if __name__ == "__main__":
    register_fonts()
    root = tk.Tk()
    PulseApp(root)
    root.mainloop()
