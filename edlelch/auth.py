"""Nutzer, Rollen und Passwörter für die Web-App.

Passwörter werden nie im Klartext gespeichert, sondern als PBKDF2-SHA256-Hash mit eigenem
Salz je Passwort (werkzeug.security). Es gibt zwei Rollen:

  admin      darf alles
  redakteur  darf Marker setzen, Marker benennen und Notizen an Markern schreiben
"""
from __future__ import annotations

import threading
import time

from werkzeug.security import check_password_hash, generate_password_hash

ROLES = {"admin": "Admin", "redakteur": "Redakteur"}
HASH_METHOD = "pbkdf2:sha256:600000"
MIN_PASSWORD = 8
# Hash eines Zufallswerts: wird geprüft, wenn es den Nutzer nicht gibt, damit die Antwort
# gleich lange dauert und sich Nutzernamen nicht an der Laufzeit erraten lassen.
_DUMMY = generate_password_hash("kein-nutzer", method=HASH_METHOD)


def clean_name(name: str) -> str:
    name = " ".join(str(name or "").split())
    if not 1 <= len(name) <= 40:
        raise ValueError("Der Nutzername braucht 1 bis 40 Zeichen")
    return name


def check_role(role: str) -> str:
    if role not in ROLES:
        raise ValueError("Unbekannte Rolle. Es gibt Admin und Redakteur.")
    return role


def hash_password(password: str) -> str:
    password = str(password or "")
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Das Passwort braucht mindestens {MIN_PASSWORD} Zeichen")
    if len(password) > 200:
        raise ValueError("Das Passwort ist zu lang")
    return generate_password_hash(password, method=HASH_METHOD)


def verify_password(pwhash: str | None, password: str) -> bool:
    return check_password_hash(pwhash or _DUMMY, str(password or "")) and pwhash is not None


class Throttle:
    """Bremst das Durchprobieren von Passwörtern: nach fünf Fehlversuchen eine Minute Pause."""
    LIMIT = 5
    WINDOW = 300.0
    PAUSE = 60.0

    def __init__(self):
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}

    def blocked(self, key: str) -> float:
        """Sekunden, die dieser Schlüssel noch gesperrt ist (0 = frei)."""
        with self._lock:
            return max(0.0, self._blocked.get(key, 0.0) - time.monotonic())

    def failed(self, key: str) -> None:
        now = time.monotonic()
        with self._lock:
            fails = [t for t in self._fails.get(key, []) if now - t < self.WINDOW] + [now]
            self._fails[key] = fails
            if len(fails) >= self.LIMIT:
                self._blocked[key] = now + self.PAUSE
                self._fails[key] = []

    def succeeded(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)
            self._blocked.pop(key, None)
