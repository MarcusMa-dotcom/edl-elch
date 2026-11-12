"""Timecode-Rechnung: Bildraten, Frames <-> HH:MM:SS:FF, Drop-Frame."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Rate:
    key: str      # Kennung, z. B. "25" oder "29.97df"
    base: int     # Zählbasis des Timecodes: 24, 25 oder 30 (LTC), 50 oder 60 (Aufnahmeformat)
    ntsc: bool    # True: tatsächliche Rate = base * 1000 / 1001
    drop: bool    # Drop-Frame-Zählung (nur bei 29.97 und 59.94)

    @property
    def fps(self) -> float:
        return self.base * 1000.0 / 1001.0 if self.ntsc else float(self.base)

    @property
    def day_frames(self) -> int:
        """Anzahl Frames, nach denen der Timecode wieder bei 00:00:00:00 steht."""
        if self.drop:
            return 24 * 6 * 17982 * (self.base // 30)   # 2 589 408 bei 29,97
        return 24 * 3600 * self.base

    @property
    def label(self) -> str:
        names = {
            "23.976": "23,976 fps", "24": "24 fps", "25": "25 fps",
            "29.97": "29,97 fps NDF", "29.97df": "29,97 fps DF", "30": "30 fps",
            "47.952": "47,952 fps", "48": "48 fps", "50": "50 fps",
            "59.94": "59,94 fps NDF", "59.94df": "59,94 fps DF", "60": "60 fps",
        }
        return names[self.key]


RATES: dict[str, Rate] = {
    "23.976": Rate("23.976", 24, True, False),
    "24": Rate("24", 24, False, False),
    "25": Rate("25", 25, False, False),
    "29.97": Rate("29.97", 30, True, False),
    "29.97df": Rate("29.97df", 30, True, True),
    "30": Rate("30", 30, False, False),
}
DEFAULT_RATE = RATES["25"]

# Aufnahmeformate mit doppelter Bildrate. LTC zählt höchstens 30 Bilder, bei 50p oder 60p
# gilt deshalb jede Timecode-Nummer für zwei Bilder. Zu jedem Format: die passenden LTC-Raten.
RECORD_FORMATS: dict[str, tuple[str, ...]] = {
    "50": ("25",),
    "59.94": ("29.97", "29.97df"),
    "60": ("30",),
}
RECORD_LABELS = {"tc": "wie der Timecode", "50": "50p", "59.94": "59,94p", "60": "60p"}
_DOUBLED = {"23.976": "47.952", "24": "48", "25": "50", "29.97": "59.94", "29.97df": "59.94df", "30": "60"}


def doubled(rate: Rate) -> Rate:
    """Bildrate einer Aufnahme, die je Timecode-Nummer zwei Bilder hat (25 -> 50)."""
    return Rate(_DOUBLED[rate.key], rate.base * 2, rate.ntsc, rate.drop)


def record_factor(record_fps: str, ltc: Rate) -> tuple[int, str]:
    """Wie viele Bilder der Aufnahme auf eine Timecode-Nummer kommen: (1 oder 2, Problem).

    Passt das gewählte Aufnahmeformat nicht zum Timecode, ist der Faktor 1 und das Problem
    als Text beschrieben.
    """
    if record_fps in (None, "", "tc"):
        return 1, ""
    wanted = RECORD_FORMATS.get(str(record_fps))
    if wanted is None:
        return 1, f"Unbekanntes Aufnahmeformat: {record_fps}"
    if ltc.key in wanted:
        return 2, ""
    need = " oder ".join(RATES[k].label for k in wanted)
    return 1, (f"Das Aufnahmeformat {RECORD_LABELS[record_fps]} passt nicht zum Timecode mit {ltc.label}. "
               f"Dafür muss der Timecode mit {need} laufen.")


def rate_from_measurement(fps: float, drop_flag: bool) -> Rate:
    """Bildrate aus gemessener LTC-Framedauer und dem Drop-Frame-Bit bestimmen."""
    base = min((24, 25, 30), key=lambda b: abs(fps - b))
    ntsc = base != 25 and (fps / base) < 0.9995
    if base == 30 and drop_flag:
        return RATES["29.97df"]
    if base == 30:
        return RATES["29.97"] if ntsc else RATES["30"]
    if base == 24:
        return RATES["23.976"] if ntsc else RATES["24"]
    return RATES["25"]


def parts_to_frames(h: int, m: int, s: int, f: int, rate: Rate) -> int:
    if rate.drop:
        total_min = h * 60 + m
        dropped = 2 * (rate.base // 30) * (total_min - total_min // 10)
        return (h * 3600 + m * 60 + s) * rate.base + f - dropped
    return (h * 3600 + m * 60 + s) * rate.base + f


def frames_to_parts(frames: int, rate: Rate) -> tuple[int, int, int, int]:
    frames %= rate.day_frames
    if rate.drop:
        k = rate.base // 30                # 29,97: zwei Nummern je Minute fallen weg, 59,94: vier
        d, m = divmod(frames, 17982 * k)   # Frames je 10 Minuten
        if m >= 2 * k:
            frames += 18 * k * d + 2 * k * ((m - 2 * k) // (1798 * k))
        else:
            frames += 18 * k * d
    base = rate.base
    f = frames % base
    s = (frames // base) % 60
    mi = (frames // (base * 60)) % 60
    h = (frames // (base * 3600)) % 24
    return h, mi, s, f


def frames_to_tc(frames: int, rate: Rate) -> str:
    h, m, s, f = frames_to_parts(frames, rate)
    sep = ";" if rate.drop else ":"
    return f"{h:02d}:{m:02d}:{s:02d}{sep}{f:02d}"


def tc_to_frames(tc: str, rate: Rate) -> int:
    parts = tc.replace(";", ":").split(":")
    if len(parts) != 4:
        raise ValueError(f"Kein gültiger Timecode: {tc!r}")
    h, m, s, f = (int(p) for p in parts)
    return parts_to_frames(h, m, s, f, rate)
