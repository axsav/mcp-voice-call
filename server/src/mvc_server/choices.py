"""The three speech choices of a call, the names the call page sends and what each one means."""
from dataclasses import dataclass

SPEEDS = {"slow": 0.85, "normal": 1.0, "fast": 1.2}  # speaking speed factor
PACES = ("short", "normal", "long")  # how long a silence ends the user's turn
SHORT_PACE_MS = 600
LONG_PACE_MS = 1500  # the normal pace is MVC_END_SILENCE_MS
BEAMS = {"fast": 1, "accurate": 5}  # the listening service's beam size


@dataclass
class SpeechChoices:
    speed: str = "normal"
    pace: str = "normal"
    listening: str = "accurate"

    def set(self, setting, value) -> bool:
        """Takes one choice; False, and no change, for anything but a known setting with one of its names."""
        names = {"speed": tuple(SPEEDS), "pace": PACES, "listening": tuple(BEAMS)}
        if not isinstance(setting, str) or not isinstance(value, str) or setting not in names:
            return False
        if value not in names[setting]:
            return False
        setattr(self, setting, value)
        return True

    def speed_factor(self) -> float:
        return SPEEDS[self.speed]

    def end_silence_ms(self, normal_ms: int) -> int:
        return {"short": SHORT_PACE_MS, "long": LONG_PACE_MS}.get(self.pace, normal_ms)

    def beam(self) -> int:
        return BEAMS[self.listening]

    def as_dict(self) -> dict:
        return {"speed": self.speed, "pace": self.pace, "listening": self.listening}
