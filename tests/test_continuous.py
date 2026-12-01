"""Behavioral tests for continuous OSC/MIDI mapping and calibration."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

# These tests use recording doubles, not hardware or an OS MIDI backend.
if 'bleak' not in sys.modules:
    bleak = types.ModuleType('bleak'); bleak.BleakClient = object; bleak.BleakScanner = object
    sys.modules['bleak'] = bleak
if 'mido' not in sys.modules:
    mido = types.ModuleType('mido')
    mido.Message = lambda kind, **kwargs: types.SimpleNamespace(type=kind, **kwargs)
    sys.modules['mido'] = mido
if 'pythonosc.udp_client' not in sys.modules:
    package = types.ModuleType('pythonosc'); udp = types.ModuleType('pythonosc.udp_client')
    class RecordingOSC:
        def __init__(self, host, port): self.address=(host,port); self.messages=[]
        def send_message(self, address, value): self.messages.append((address,value))
    udp.SimpleUDPClient = RecordingOSC
    sys.modules['pythonosc'] = package; sys.modules['pythonosc.udp_client'] = udp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pulse_control import PulseApp, CalibrationHold, motion_outputs, DEFAULT_OUTPUT_RANGES, validate_output_ranges

class Var:
    def __init__(self, value=None): self.value=value
    def get(self): return self.value
    def set(self, value): self.value=value

class Port:
    def __init__(self): self.messages=[]
    def send(self, message): self.messages.append(message)
    def close(self): pass

class ContinuousOutputTests(unittest.TestCase):
    def make_app(self, directory):
        app=PulseApp.__new__(PulseApp)
        app.connected=True; app.sample=None; app.offset_roll=app.offset_pitch=0
        app.output_ranges={axis: values.copy() for axis, values in DEFAULT_OUTPUT_RANGES.items()}
        app.calibration_file=Path(directory)/'zero.json'; app.calibration_hold=CalibrationHold()
        app.reverse_pitch=Var(False); app.osc_enabled=Var(True); app.osc_target=('127.0.0.1',9000)
        app.osc=None; app.osc_address=None; app.midi_enabled=Var(True); app.midi_port=Port()
        app.last_cc=(None,None); app.button_note_on=False; app.last_button=False
        for name in ('roll_text','pitch_text','button_text','roll_degrees','pitch_degrees', 'osc_status','midi_status','detail'):
            setattr(app,name,Var())
        return app

    def test_endpoints_center_clamping_and_pitch_reversal(self):
        self.assertEqual(motion_outputs(0, 0), (50, 50))
        self.assertEqual(motion_outputs(-90, -90), (0, 0))
        self.assertEqual(motion_outputs(90, 90), (100, 100))
        self.assertEqual(motion_outputs(-150, 150), (0, 100))
        self.assertEqual(motion_outputs(0, -90, True), (50, 100))
        self.assertEqual(motion_outputs(0, 90, True), (50, 0))

    def test_osc_and_midi_are_continuous_and_button_has_edges(self):
        with tempfile.TemporaryDirectory() as d:
            a=self.make_app(d)
            a.process_sample({'roll':0, 'pitch':-90, 'button':False, 'imu':True})
            self.assertEqual(a.osc.messages, [('/pulse/roll',50.0),('/pulse/pitch',0.0),('/pulse/button',0)])
            self.assertEqual([(m.type,m.control,m.value) for m in a.midi_port.messages], [('control_change',1,64),('control_change',2,0)])
            a.process_sample({'roll':90,'pitch':90,'button':True,'imu':True})
            a.process_sample({'roll':90,'pitch':90,'button':True,'imu':True})
            self.assertEqual(a.osc.messages[-3:], [('/pulse/roll',100.0),('/pulse/pitch',100.0),('/pulse/button',1)])
            self.assertEqual(sum(m.type=='note_on' for m in a.midi_port.messages),1)
            a.process_sample({'roll':90,'pitch':90,'button':False,'imu':True})
            self.assertEqual(a.osc.messages[-1],('/pulse/button',0))
            self.assertEqual(sum(m.type=='note_off' for m in a.midi_port.messages),1)
            self.assertFalse(any('position' in path for path,_ in a.osc.messages))

    def test_calibrate_by_computer_and_three_second_hold(self):
        with tempfile.TemporaryDirectory() as d:
            a=self.make_app(d)
            a.process_sample({'roll':20,'pitch':-10,'button':False,'imu':True})
            a.zero()
            self.assertEqual((a.offset_roll,a.offset_pitch),(20,-10))
            self.assertEqual(a.osc.messages[-3:-1],[('/pulse/roll',50.0),('/pulse/pitch',50.0)])
            self.assertTrue(a.calibration_file.exists())
            for i in range(32):
                with patch('pulse_control.time.monotonic',return_value=i/10):
                    a.process_sample({'roll':-30,'pitch':15,'button':True,'imu':True})
            self.assertEqual((a.offset_roll,a.offset_pitch),(-30,15))
            self.assertEqual(a.osc.messages[-3:-1],[('/pulse/roll',50.0),('/pulse/pitch',50.0)])
            with patch('pulse_control.time.monotonic',return_value=3.2):
                a.process_sample({'roll':-20,'pitch':25,'button':True,'imu':True})
            self.assertEqual((a.offset_roll,a.offset_pitch),(-30,15))

    def test_no_imu_does_not_emit_angles_or_calibrate(self):
        with tempfile.TemporaryDirectory() as d:
            a=self.make_app(d)
            a.process_sample({'roll':0,'pitch':0,'button':True,'imu':False})
            self.assertEqual(a.osc.messages,[('/pulse/button',1)])
            a.zero()
            self.assertFalse(a.calibration_file.exists())

    def test_custom_osc_and_midi_ranges_are_independent(self):
        with tempfile.TemporaryDirectory() as d:
            a=self.make_app(d)
            a.output_ranges=validate_output_ranges({
                'roll': {'osc_min': '-1', 'osc_max': '1', 'midi_min': '20', 'midi_max': '100'},
                'pitch': {'osc_min': '100', 'osc_max': '0', 'midi_min': '127', 'midi_max': '0'}})
            a.process_sample({'roll':0,'pitch':-90,'button':False,'imu':True})
            self.assertEqual(a.osc.messages, [('/pulse/roll',0.0),('/pulse/pitch',100.0),('/pulse/button',0)])
            self.assertEqual([(m.control,m.value) for m in a.midi_port.messages],[(1,60),(2,127)])
            with self.assertRaises(ValueError):
                validate_output_ranges({'roll': {'osc_min': 0, 'osc_max': 100, 'midi_min': 0, 'midi_max': 128}, 'pitch': a.output_ranges['pitch']})

if __name__=='__main__': unittest.main()
