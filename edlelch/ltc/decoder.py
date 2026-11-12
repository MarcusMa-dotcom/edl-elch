"""LTC-Decoder (SMPTE 12M, Biphase-Mark) für Audioblöcke.

Arbeitet rein auf Abtastwerten und kennt keine Uhrzeit. Für jedes erkannte
LTC-Frame liefert er den Timecode und die Abtastposition, an der das Frame
endet. Die Zuordnung zur Rechneruhr macht der Aufrufer (siehe audio.py).

Ohne native Bibliothek, damit dasselbe Modul auf macOS, Windows und dem
Raspberry Pi läuft.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

# Die letzten 16 Bit eines LTC-Frames in Senderichtung: 0011 1111 1111 1101
SYNC_WORD = 0x3FFD
MASK_80 = (1 << 80) - 1


@dataclass(frozen=True)
class LTCFrame:
    hours: int
    minutes: int
    seconds: int
    frames: int
    drop_frame: bool
    end_sample: float              # absolute Abtastposition des Frame-Endes
    length_samples: float | None   # Dauer dieses Frames in Abtastwerten

    @property
    def text(self) -> str:
        sep = ";" if self.drop_frame else ":"
        return f"{self.hours:02d}:{self.minutes:02d}:{self.seconds:02d}{sep}{self.frames:02d}"


class LTCDecoder:
    def __init__(self, samplerate: float):
        self.samplerate = float(samplerate)
        # Ein Bit dauert je nach Bildrate sr/2400 (30 fps) bis sr/1918 (23,976 fps).
        # Halbe Bits (zwei Flanken = "1") liegen sicher unter sr/3000, ganze darüber.
        self._split = self.samplerate / 3000.0
        self._min_short = self.samplerate / 6500.0
        self._max_long = self.samplerate / 1500.0
        self._pos = 0               # absolute Position des nächsten Blockanfangs
        self._prev_sample = 0.0
        self._state = 0             # Schmitt-Trigger: -1, 0 (unbekannt), +1
        self._envelope = 0.0
        self._last_edge: float | None = None
        self._half = False          # erste Hälfte einer "1" gesehen
        self._reg = 0
        self._nbits = 0
        self._last_sync_end: float | None = None
        self.peak = 0.0             # Spitzenpegel des letzten Blocks (0..1)

    def _reset_bits(self) -> None:
        self._half = False
        self._reg = 0
        self._nbits = 0

    def feed(self, block: np.ndarray) -> list[LTCFrame]:
        """Einen Mono-Block (float, -1..1) verarbeiten und fertige Frames liefern."""
        x = np.asarray(block, dtype=np.float32)
        n = x.shape[0]
        if n == 0:
            return []
        peak = float(np.max(np.abs(x)))
        self.peak = peak
        # Hüllkurve: steigt sofort, fällt langsam. Schwelle bei 20 % davon,
        # damit Rauschen in Pausen keine Flanken erzeugt.
        self._envelope = max(peak, self._envelope * 0.95)
        thr = max(0.2 * self._envelope, 0.002)

        s = np.zeros(n, dtype=np.int8)
        s[x > thr] = 1
        s[x < -thr] = -1
        idx = np.where(s != 0, np.arange(n), -1)
        np.maximum.accumulate(idx, out=idx)
        filled = np.where(idx >= 0, s[np.maximum(idx, 0)], self._state)
        prev = np.concatenate(([self._state], filled[:-1]))
        flips = np.flatnonzero((filled != prev) & (prev != 0))

        out: list[LTCFrame] = []
        base = self._pos
        for i in flips:
            i = int(i)
            # Nulldurchgang zwischen x[i-1] und x[i] linear schätzen
            a = float(x[i - 1]) if i > 0 else self._prev_sample
            b = float(x[i])
            frac = a / (a - b) if (a > 0) != (b > 0) and a != b else 1.0
            p = base + i - 1 + frac
            frame = self._edge(p)
            if frame is not None:
                out.append(frame)

        self._state = int(filled[-1])
        self._prev_sample = float(x[-1])
        self._pos += n
        return out

    def _edge(self, p: float) -> LTCFrame | None:
        last = self._last_edge
        self._last_edge = p
        if last is None:
            return None
        d = p - last
        if d < self._min_short or d > self._max_long:
            self._reset_bits()
            return None
        if d < self._split:
            if not self._half:
                self._half = True
                return None
            self._half = False
            bit = 1
        else:
            if self._half:      # ganzes Bit mitten in einer "1": neu ausrichten
                self._reset_bits()
                return None
            bit = 0
        self._reg = ((self._reg << 1) | bit) & MASK_80
        self._nbits += 1
        if self._nbits >= 80 and (self._reg & 0xFFFF) == SYNC_WORD:
            return self._decode(p)
        return None

    def _field(self, start: int, width: int) -> int:
        """BCD-Feld lesen. Bit 0 des LTC-Frames ist das älteste (Bit 79 im Register)."""
        value = 0
        for k in range(width):
            value |= ((self._reg >> (79 - (start + k))) & 1) << k
        return value

    def _decode(self, end: float) -> LTCFrame | None:
        f_units, f_tens = self._field(0, 4), self._field(8, 2)
        s_units, s_tens = self._field(16, 4), self._field(24, 3)
        m_units, m_tens = self._field(32, 4), self._field(40, 3)
        h_units, h_tens = self._field(48, 4), self._field(56, 2)
        drop = bool(self._field(10, 1))
        if max(f_units, s_units, m_units, h_units) > 9:
            return None
        frames = f_tens * 10 + f_units
        seconds = s_tens * 10 + s_units
        minutes = m_tens * 10 + m_units
        hours = h_tens * 10 + h_units
        if frames > 29 or seconds > 59 or minutes > 59 or hours > 23:
            return None
        length = None
        if self._last_sync_end is not None:
            d = end - self._last_sync_end
            if self.samplerate / 31.0 < d < self.samplerate / 23.0:
                length = d
        self._last_sync_end = end
        return LTCFrame(hours, minutes, seconds, frames, drop, end, length)
