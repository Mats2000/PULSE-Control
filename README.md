# PULSE Control — powered by SENTIA Instruments

PULSE Control connects to the PULSE glove over Bluetooth and sends continuous roll, pitch, and button values over OSC and MIDI. This version uses continuous motion only; it does not use hand-position triggers or pose training.

## Connect and calibrate

1. Start PULSE Control and power the glove. The app searches for it automatically. If several gloves appear, select yours and click **Connect**.
2. Hold your hand in your comfortable starting orientation and click **Set current hand as zero**. Roll and pitch will both read 50. Once a button is wired, holding it for three seconds also sets zero. The zero setting is saved.
3. Tilt your hand down. If the pitch value increases instead of moving toward 0, enable **Reverse pitch direction**. That setting is saved.

The current firmware uses a gravity-based tilt estimate, not full 3D orientation or hand location. Keep the sensor mounted consistently. During fast motion the values can be affected by acceleration.

## OSC

OSC is enabled by default and sends to `127.0.0.1:9000`. Set your receiver to listen on the same port. The host and port can be changed in the app.

| Address | Value | Meaning |
| --- | --- | --- |
| `/pulse/roll` | Float, 0–100 | Center is 50; the two sides reach 0 and 100. |
| `/pulse/pitch` | Float, 0–100 | Center is 50; tilt down toward 0, up toward 100. |
| `/pulse/button` | Integer, 0 or 1 | Released is 0, pressed is 1. |

By default, each axis maps −90° to 0, 0° to 50, and +90° to 100; values outside that range are clamped. The pitch direction switch reverses its mapping to suit the sensor mounting. Use **Output ranges…** to adjust each axis’s OSC and MIDI endpoints independently. Defaults are OSC 0–100 and MIDI 0–127; swapping endpoints reverses that output. Changing an OSC range changes its displayed values and center accordingly. OSC sends the button state with each sample. The 3-second calibration hold begins as a normal button press and can therefore send a 1 before calibration completes.

## MIDI

MIDI remains available: channel 1, roll CC 1, pitch CC 2, each scaled to 0–127, and button note 60. On macOS the app attempts to create the `PULSE Glove` virtual MIDI output. Select it as an input in the receiving app. On Windows, choose a MIDI output or use a compatible virtual loopback port such as loopMIDI, then select that port in the receiving app. MIDI and OSC delivery to actual receiving apps should be checked on the target computer.

## Battery

With battery-enabled glove firmware, PULSE Control shows approximate battery percentage and voltage. This is a voltage estimate rather than a fuel-gauge measurement; the reading may be elevated while charging. Older firmware without the battery characteristic can still send motion.

## Run the source version

Requires Python 3.10–3.12 with Tkinter and Bluetooth LE:

```
python -m pip install -r requirements.txt
python pulse_control.py
```

Once dependencies are installed, use `Start_PULSE_mac.command` or `Start_PULSE_windows.bat` to open the source version. Allow Bluetooth access if prompted. The Mac test app supplied separately uses the Python 3.12 installation and packages already on that computer.

`Build_WINDOWS.bat` is a recipe to build an executable on Windows with Python 3.12 and an internet connection. The Windows executable, Bluetooth, OSC and MIDI have not been verified on Windows. No virtual MIDI driver is included.

Calibration is saved in `pulse_calibration.json`. The optional OSC/MIDI endpoints and pitch direction are saved separately. The source version stores its files alongside the Python script; the Mac test app stores them in the `PULSE_Control_Data` folder next to the app. Windows packaged builds use `%LOCALAPPDATA%\\SENTIA Instruments\\PULSE Control`. Existing saved position and old mapping files are left in place but are not used by this version.

The glove firmware is in `firmware/PULSE_Glove/PULSE_Glove.ino`. The button connects D6 to GND using the internal pull-up. Bluetooth is unencrypted in this prototype. Exo 2 and Sora are included under their SIL Open Font Licenses.
