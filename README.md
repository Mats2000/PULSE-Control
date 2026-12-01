# PULSE Control — powered by SENTIA Instruments

PULSE Control receives Bluetooth data from the PULSE glove and sends hand motion, button presses, and taught hand-position triggers over OSC and MIDI. This is a prototype: the Windows executable and end-to-end OSC/MIDI delivery have not yet been built or tested on Windows.

## Start the source version

The source version requires Python 3.10–3.12 with Tkinter, Bluetooth LE, and the packages in `requirements.txt`:

```
python -m pip install -r requirements.txt
python pulse_control.py
```

On macOS, use `python3` if needed. Once dependencies are installed, `Start_PULSE_mac.command` and `Start_PULSE_windows.bat` are convenient launchers for the source version. Allow Bluetooth access if your operating system asks.

Power the glove. PULSE searches for it automatically and retries after a disconnection. If more than one glove is found, select yours and choose **Connect glove**. Set the starting orientation as zero before teaching positions: hold your hand still and select **Set current hand as zero** in the app. Once a physical button is connected, you can also hold it for 3 seconds. The glove must be connected and sending valid IMU data. Zero is saved. Positions are relative to that zero, so use the same starting pose and keep the glove mounted the same way when calibrating again.

## Starter positions

The app adds six editable starter positions the first time it runs: Down, Left, Right, Up, Flat, and Palm flipped. They are approximate tilt angles relative to the saved zero (assumed to be flat, palm down), not measurements of your particular glove. Sensor mounting determines the actual axis directions, so test and retrain each position. Select one, click **Calibrate position**, and hold the hand position still during the countdown and recording. The app replaces the previous examples and saves that position automatically. You can use **Add example** to add more variations and **Save position** to keep them. Each has a unique OSC address, MIDI note, and ±20° of accepted roll and pitch. Button conditions are ignored by default, so the positions work without a physical button. When a button is wired, turn on **Button connected** to use each position’s saved Pressed, Released or Any condition.

These use wrist tilt relative to gravity. Turning a flat hand to point north, east, south, or west without changing its tilt is yaw, which this firmware cannot reliably distinguish.

## Teach a hand position

1. In **Hand positions**, select the saved position (for example, Down), choose **Calibrate position**, and move your hand into that pose during the countdown. Hold still until recording finishes; the app saves it automatically.
2. If useful, choose **Add example** to record more variations of the same pose, then select **Save position**. This helps the app recognize your comfortable range of motion.
3. Name the position. With **Button connected** turned off, matching uses only orientation. Once a button is wired, turn it on and choose whether each position requires **Pressed**, **Released**, or **Any**.
4. Choose a MIDI note and optionally an OSC address. If the address is blank, the app creates one from the position name. Select **Save position**.
5. To make a new position, select **New**, record an example, name it, and save it. Select an existing position to calibrate it again, add examples, or change its settings.

The closest matching trained position becomes active when its orientation matches. If **Button connected** is enabled, its button condition must also match. **Accepted range** controls how far roll and pitch can each move from an example and still match (from ±5° to ±90°, in 5° steps). For example, ±20° accepts each axis within 20° of a recorded example. Teach distinct poses and choose a smaller range when they overlap. The app sends OSC `1` on entry and `0` on exit and a MIDI note-on / note-off. You can also use **Fine-tune angles** for manual ranges; choosing Done there replaces that position's recorded examples with the manual range. Older saved manual positions remain compatible.

The glove currently measures gravity-based roll and pitch. It cannot reliably distinguish yaw or track the hand's location, so different hand orientations can sometimes produce similar readings. Movement acceleration can also affect the estimate.

## Battery estimate

With the battery-enabled firmware, the app shows an approximate percentage and measured voltage for the attached single-cell LiPo. The glove sends a reading when the app connects and about every 10 seconds. The 180 mAh cell capacity does not determine the percentage: this is a voltage estimate, not a fuel gauge, and voltage may be elevated while charging. A runtime estimate requires measured current. The battery indicator shows unavailable when the firmware does not supply a valid reading. The battery must be connected to the XIAO battery pads for a meaningful reading; USB alone is not a reliable test for a battery.

Firmware keeps the XIAO's `VBAT_ENABLE` low for safe voltage sensing, as recommended by Seeed. The custom characteristic (`b7cf0003-734f-4e32-8934-a6874ee1ba02`) is three bytes: little-endian uint16 millivolts followed by uint8 estimated percentage; 0 mV and 255 means unavailable. Existing firmware without that characteristic still connects for motion.

## Connect your music or visual software

- **OSC:** enabled by default, sending to `127.0.0.1` on port `9000`. Set your receiving software to listen on the same port. Choose another host and port in PULSE if needed.
- **MIDI on macOS:** PULSE attempts to create a virtual MIDI output called `PULSE Glove`. Select that input in your DAW or other MIDI software.
- **MIDI on Windows:** select a MIDI output. For software-to-software MIDI, install and create a compatible virtual MIDI loopback port if your Windows setup does not already provide one (for example, loopMIDI). PULSE attempts to select recognized loopback ports automatically. Select the same port as an input in your DAW. PULSE shows a message when no suitable port is available.

A 3-second calibration hold also starts as a normal button press: button and position-trigger messages may be sent before calibration completes. Release the button after zeroing. The receiver must be running and listening for messages. MIDI and OSC delivery to a receiver still needs testing on the target computers.

Continuous OSC messages are `/pulse/roll`, `/pulse/pitch` (floats), and `/pulse/button` (0 or 1). Continuous MIDI uses channel 1, CC 1 for roll, CC 2 for pitch, and note 60 for the button. Position messages use the per-position OSC address and MIDI note. Use **Motion ranges** to set each axis's movement limits and independent OSC and MIDI output ranges; values outside the movement range are clamped, and reversing output endpoints reverses the mapping. MIDI endpoints are integers from 0 to 127.

## Build a Windows executable

`Build_WINDOWS.bat` is a build recipe, not a prebuilt app. Run it on a Windows build computer with Python 3.12, Tkinter, and an internet connection. It installs build dependencies into `.build-venv` and creates `dist\PULSE Control.exe`. End users of that executable should not need Python, but Windows Bluetooth, OSC, MIDI loopback, and the packaged executable must be tested on Windows before distribution. The build does not install a virtual MIDI driver.

The source version saves calibration, positions, and movement mappings beside the Python files when the folder is writable. The packaged Windows build stores them under `%LOCALAPPDATA%\SENTIA Instruments\PULSE Control`.

The firmware uses button wiring D6 to GND with the onboard pull-up. Bluetooth is unencrypted in this prototype. SENTIA styling uses Exo 2 and Sora; included typefaces are covered by the SIL Open Font License in `fonts/`.

## Glove firmware

The XIAO nRF52840 Sense Arduino sketch is in `firmware/PULSE_Glove/PULSE_Glove.ino`. It uses the Seeed nRF52 core, the onboard LSM6DS3 IMU and a momentary button from D6 to GND. The sketch broadcasts the PULSE BLE service and streams roll, pitch, button state, and battery voltage.
