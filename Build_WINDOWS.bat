@echo off
setlocal
cd /d "%~dp0"
echo Building PULSE Control for Windows...
py -3.12 --version >nul 2>&1
if errorlevel 1 (
  echo Python 3.12 is required on this BUILD computer. End users will not need Python.
  pause
  exit /b 1
)
py -3.12 -m venv .build-venv
if errorlevel 1 goto :error
call .build-venv\Scripts\activate.bat
python -m pip install --upgrade pip
if errorlevel 1 goto :error
python -m pip install -r requirements.txt "pyinstaller>=6.0,<7"
if errorlevel 1 goto :error
python -m PyInstaller --noconfirm --clean --onefile --windowed --name "PULSE Control" --collect-all bleak --collect-all rtmidi --collect-submodules mido.backends --hidden-import mido.backends.rtmidi --add-data "fonts;fonts" --add-data "sentia_logo.png;." pulse_control.py
if errorlevel 1 goto :error
echo.
echo Built: dist\PULSE Control.exe
echo Test Bluetooth, OSC, and a Windows MIDI loopback on this computer before distributing.
pause
exit /b 0
:error
echo Build failed. See the messages above.
pause
exit /b 1
