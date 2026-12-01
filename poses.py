"""Configurable orientation-and-button triggers for PULSE Control."""
import math
import re
import statistics

BUTTON_OPTIONS = ("Any", "Pressed", "Released")


def summarize_training(samples):
    """Produce one example from about a second of still, live orientation samples."""
    if len(samples) < 10:
        raise ValueError("Not enough glove data. Check the connection and try again.")
    sin_sum = sum(math.sin(math.radians(roll)) for roll, _ in samples)
    cos_sum = sum(math.cos(math.radians(roll)) for roll, _ in samples)
    if math.hypot(sin_sum, cos_sum) / len(samples) < 0.75:
        raise ValueError("The hand moved too much. Hold the pose still and try again.")
    roll = math.degrees(math.atan2(sin_sum, cos_sum))
    pitch = statistics.median(pitch for _, pitch in samples)
    roll_deviation = statistics.median(abs((x - roll + 180) % 360 - 180) for x, _ in samples)
    pitch_deviation = statistics.median(abs(y - pitch) for _, y in samples)
    if max(roll_deviation, pitch_deviation) > 12:
        raise ValueError("The hand moved too much. Hold the pose still and try again.")
    return {"roll": round(roll, 2), "pitch": round(pitch, 2)}


def validate_pose(raw):
    name = str(raw.get("name", "")).strip()
    address = str(raw.get("osc", "")).strip()
    identifier = str(raw.get("id", "")).strip()
    if not identifier or not name or len(name) > 48:
        raise ValueError("Enter a name of up to 48 characters.")
    if not re.fullmatch(r"/[A-Za-z0-9_/-]+", address) or "//" in address or address.endswith("/"):
        raise ValueError("Use an OSC address like /pulse/pose/up (letters, numbers, _ and /).")
    values = {}
    for key in ("roll_min", "roll_max", "pitch_min", "pitch_max"):
        try:
            value = float(raw[key])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Enter valid movement limits in degrees.") from None
        if not math.isfinite(value) or abs(value) > 360:
            raise ValueError("Movement limits must be finite and between -360° and 360°.")
        values[key] = value
    if values["roll_min"] > values["roll_max"] or values["pitch_min"] > values["pitch_max"]:
        raise ValueError("Each position minimum must be less than or equal to its maximum.")
    try:
        note = int(str(raw["note"]).strip())
    except (KeyError, TypeError, ValueError):
        raise ValueError("MIDI note must be a whole number from 0 to 127.") from None
    if not 0 <= note <= 127:
        raise ValueError("MIDI note must be a whole number from 0 to 127.")
    button = raw.get("button", "Any")
    if button not in BUTTON_OPTIONS:
        raise ValueError("Choose Any, Pressed or Released for the button.")
    validated = {"id": identifier, "name": name, "osc": address, "note": note, "button": button, **values}
    if "examples" in raw:
        examples = raw["examples"]
        if not isinstance(examples, list) or not 1 <= len(examples) <= 100:
            raise ValueError("Train between 1 and 100 examples for this position.")
        cleaned = []
        try:
            tolerance = float(raw["tolerance"])
            for example in examples:
                roll, pitch = float(example["roll"]), float(example["pitch"])
                if not all(math.isfinite(x) and abs(x) <= 360 for x in (roll, pitch)):
                    raise ValueError
                cleaned.append({"roll": roll, "pitch": pitch})
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValueError("Invalid training examples or sensitivity.") from None
        if not math.isfinite(tolerance) or not 0 < tolerance <= 90:
            raise ValueError("Training sensitivity must be from 0 to 90 degrees.")
        validated["examples"], validated["tolerance"] = cleaned, tolerance
    return validated


def trained_distance(pose, roll, pitch):
    """Distance from the nearest taught example, or infinity outside its window."""
    tolerance = pose["tolerance"]
    scores = []
    for example in pose["examples"]:
        dr = abs((roll - example["roll"] + 180) % 360 - 180)
        dp = abs(pitch - example["pitch"])
        if max(dr, dp) <= tolerance:
            scores.append((dr / tolerance) ** 2 + (dp / tolerance) ** 2)
    return min(scores, default=math.inf)


def matches(pose, roll, pitch, button, imu_ok=True, ignore_button=False):
    # Roll is circular: a captured interval around +180° also spans -180°.
    roll_matches = any(pose["roll_min"] <= roll + shift <= pose["roll_max"] for shift in (-360, 0, 360))
    orientation_matches = (trained_distance(pose, roll, pitch) < math.inf
                           if pose.get("examples") else
                           roll_matches and pose["pitch_min"] <= pitch <= pose["pitch_max"])
    return bool(imu_ok and orientation_matches and
                (ignore_button or pose["button"] == "Any" or
                 (pose["button"] == "Pressed" and button) or
                 (pose["button"] == "Released" and not button)))


class PoseTracker:
    def __init__(self):
        self.active = set()

    def update(self, poses, roll, pitch, button, imu_ok=True, ignore_button=False):
        # Trained poses compete: one hand can only be in one trained pose at a time.
        # Legacy manual angle rules retain their original ability to overlap.
        manual = {p["id"] for p in poses if not p.get("examples") and matches(p, roll, pitch, button, imu_ok, ignore_button)}
        trained = [p for p in poses if p.get("examples") and matches(p, roll, pitch, button, imu_ok, ignore_button)]
        if trained:
            # Explicit button conditions beat "Any" in otherwise ambiguous cases.
            specific = [] if ignore_button else [p for p in trained if p["button"] != "Any"]
            candidates = specific or trained
            best = min(candidates, key=lambda p: trained_distance(p, roll, pitch))
            current = next((p for p in candidates if p["id"] in self.active), None)
            if current and trained_distance(current, roll, pitch) <= trained_distance(best, roll, pitch) + 0.12:
                best = current
            manual.add(best["id"])
        now = manual
        entered, exited = now - self.active, self.active - now
        self.active = now
        return entered, exited

    def clear(self):
        previous = self.active
        self.active = set()
        return previous
