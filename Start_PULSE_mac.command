#!/bin/bash
cd "$(dirname "$0")" || exit 1
if [ -x /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 ]; then
    exec /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 pulse_control.py
fi
exec python3 pulse_control.py
