"""Protokoll des Programms: eine Textdatei im Datenordner, die sich herunterladen lässt.

Festgehalten wird, was für die Fehlersuche zählt: Start und Ende, Zustand von Timecode und Quelle,
jeder Programmwechsel, jede Aufnahme, Marker, Sessions, Einstellungen, Anmeldungen und Fehler.
Passwörter stehen nie im Protokoll. Die Datei wird bei 2 MB gewechselt, fünf ältere bleiben liegen.
"""
from __future__ import annotations

import io
import logging
import logging.handlers
import platform
import sys
import time
import zipfile
from pathlib import Path

log = logging.getLogger("edlelch")
log.setLevel(logging.INFO)
log.propagate = False
_handler: logging.Handler | None = None
NAME = "edlelch.log"


def setup(data_dir: Path) -> Path:
    """Protokolldatei im Datenordner öffnen. Gibt den Ordner der Protokolle zurück."""
    global _handler
    folder = Path(data_dir) / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    if _handler is not None:
        log.removeHandler(_handler)
        _handler.close()
    _handler = logging.handlers.RotatingFileHandler(folder / NAME, maxBytes=2_000_000, backupCount=5,
                                                    encoding="utf-8")
    _handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-7s %(message)s",
                                            "%Y-%m-%d %H:%M:%S"))
    log.addHandler(_handler)
    return folder


def files(folder: Path) -> list[Path]:
    """Protokolldateien, die aktuelle zuerst."""
    return sorted(Path(folder).glob(NAME + "*"), key=lambda p: (p.name != NAME, p.name))


def tail(folder: Path, lines: int = 200) -> list[str]:
    path = Path(folder) / NAME
    if not path.exists():
        return []
    if _handler is not None:
        _handler.flush()
    with open(path, "rb") as f:
        f.seek(0, 2)
        f.seek(max(0, f.tell() - 400_000))
        text = f.read().decode("utf-8", "replace")
    return text.splitlines()[-lines:]


def bundle(folder: Path, version: str, extra: str = "") -> bytes:
    """Alle Protokolldateien als ZIP, dazu eine kurze Beschreibung des Rechners."""
    if _handler is not None:
        _handler.flush()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path in files(folder):
            z.write(path, path.name)
        z.writestr("info.txt", "\n".join([
            f"EDL-Elch {version}", f"erstellt {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"System {platform.system()} {platform.release()} ({platform.machine()})",
            f"Python {sys.version.split()[0]}", extra]) + "\n")
    return buf.getvalue()
