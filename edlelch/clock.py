"""Master-Clock: ordnet jedem Zeitpunkt der Rechneruhr einen Timecode zu.

Der LTC-Leser meldet Beobachtungen (Zeitpunkt, Framezahl). Dazwischen und bei
kurzem Signalausfall läuft die Uhr mit der Bildrate weiter (Freilauf).
Ereignisse werden mit time.monotonic() gestempelt und erst danach in Timecode
umgerechnet. So blockiert kein Eingang das Lesen des Timecodes.
"""
from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

from .timecode import DEFAULT_RATE, Rate, frames_to_tc

LOCKED = "locked"        # LTC liegt an und ist plausibel
FREEWHEEL = "freewheel"  # LTC war da, fehlt gerade: Uhr läuft weiter
SYSTEM = "system"        # nie LTC gesehen: Tageszeit des Rechners


@dataclass(frozen=True)
class Reading:
    frames: int
    rate: Rate
    state: str
    frac: float = 0.0     # Lage innerhalb des Timecode-Bildes, 0 bis unter 1

    @property
    def text(self) -> str:
        return frames_to_tc(self.frames, self.rate)


class MasterClock:
    LOCK_TIMEOUT = 0.25   # Sekunden ohne LTC-Frame, bis "Freilauf" gilt
    MAX_ERROR = 0.5       # Frames Abweichung, ab der ein Sprung vermutet wird
    SMOOTHING = 0.1       # Anteil, mit dem eine Beobachtung die Uhr nachführt

    def __init__(self, fallback_rate: Rate = DEFAULT_RATE):
        self._lock = threading.Lock()
        self.fallback_rate = fallback_rate
        self._rate: Rate | None = None
        self._anchor_t = 0.0
        self._anchor_f = 0.0
        self._last_obs = 0.0
        self._good = 0
        self._bad = 0
        self._ever_locked = False
        self.jumps = 0            # wie oft der Timecode im Betrieb neu aufgesetzt wurde
        # Wird bei jedem Sprung aufgerufen: on_jump(zeitpunkt, alter_stand, neuer_stand, rate), Stände als Framezahl
        self.on_jump = None

    def reset(self) -> None:
        with self._lock:
            self._rate = None
            self._good = self._bad = 0
            self._ever_locked = False

    def observe(self, t: float, frame_pos: float, rate: Rate) -> None:
        """Zum Zeitpunkt t (monotonic) stand der Timecode bei frame_pos Frames."""
        jump = None
        with self._lock:
            if self._rate != rate or self._good == 0:
                self._jam(t, frame_pos, rate)
                return
            day = rate.day_frames
            predicted = self._anchor_f + (t - self._anchor_t) * rate.fps
            err = (frame_pos - predicted + day / 2) % day - day / 2
            if abs(err) > self.MAX_ERROR:
                self._bad += 1
                # Einzelne Ausreißer ignorieren, nach drei in Folge neu aufsetzen
                if self._bad >= 3 or self._good < 2:
                    if self._ever_locked:
                        self.jumps += 1
                        jump = (t, predicted % day, frame_pos % day, rate)
                    self._jam(t, frame_pos, rate)
            else:
                self._bad = 0
                self._good += 1
                self._anchor_t = t
                self._anchor_f = (predicted + self.SMOOTHING * err) % day
                if self._good >= 2:
                    self._ever_locked = True
            self._last_obs = t
        if jump is not None and self.on_jump is not None:
            self.on_jump(*jump)             # außerhalb der Sperre: der Empfänger darf die Uhr lesen

    def _jam(self, t: float, frame_pos: float, rate: Rate) -> None:
        self._rate = rate
        self._anchor_t = t
        self._anchor_f = frame_pos % rate.day_frames
        self._good = 1
        self._bad = 0
        self._last_obs = t

    def position(self, t: float | None = None) -> float | None:
        """Timecode als Framezahl mit Nachkommaanteil, None solange nie LTC anlag."""
        if t is None:
            t = time.monotonic()
        with self._lock:
            if not self._ever_locked or self._rate is None:
                return None
            return (self._anchor_f + (t - self._anchor_t) * self._rate.fps) % self._rate.day_frames

    def read(self, t: float | None = None) -> Reading:
        """Timecode zum Zeitpunkt t (Standard: jetzt)."""
        now = time.monotonic()
        if t is None:
            t = now
        with self._lock:
            if self._ever_locked and self._rate is not None:
                rate = self._rate
                f = self._anchor_f + (t - self._anchor_t) * rate.fps
                whole = math.floor(f + 1e-6)
                frames = int(whole) % rate.day_frames
                fresh = (now - self._last_obs) < self.LOCK_TIMEOUT
                state = LOCKED if fresh and self._good >= 2 and self._bad == 0 else FREEWHEEL
                return Reading(frames, rate, state, min(0.999999, max(0.0, f - whole)))
            rate = self.fallback_rate
        wall = time.time() - (now - t)
        lt = time.localtime(wall)
        secs = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + (wall % 1.0)
        # Tageszeit wird mit der Nennrate gezählt (bei 29,97/23,976 läuft sie dadurch
        # minimal anders als ein echter Timecode, das ist nur der Notbehelf ohne LTC).
        pos = secs * (rate.fps if rate.drop else rate.base)
        frames = int(pos)
        return Reading(frames % rate.day_frames, rate, SYSTEM, pos - frames)
