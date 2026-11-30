"""Dauerhafte Ablage in SQLite.

Jedes Ereignis wird sofort mit eigenem Commit geschrieben (WAL, synchronous=FULL),
damit bei Stromausfall höchstens das gerade laufende Ereignis fehlt.
"""
from __future__ import annotations

import copy
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

MAX_CAMERAS = 99
PROGRAM_INPUT = 0     # Nummer des Programm-Feeds (Rückfall, wenn keine Kamera auf Sendung ist)

DEFAULT_CONFIG = {
    "global_offset": 0,     # Frames, wirkt auf alle Schnitte (Laufzeit Mischer -> Logger)
    "mix_min_frames": 2,    # zwei Kameras kürzer rot als das: harter Schnitt
    "mix_max_seconds": 10,  # länger als das: keine Blende, sondern Hinweis-Marker (0 = keine Grenze)
    # input: Nummer der Kamera (1 bis 99). tally: Nummer, unter der die Quelle diese Kamera meldet
    # (TSL-Adresse ab der ersten Adresse gezählt, Eingang am ATEM, Kontakt am Arduino).
    "cameras": [
        {"input": i, "tally": i, "name": f"Kamera {i}", "reel": f"CAM{i}", "clip": "", "offset": 0}
        for i in range(1, 9)
    ],
    # Rückfall auf das Programm: Ist keine Kamera auf Sendung, wird auf die Programm-Aufzeichnung geschnitten.
    "program": {"enabled": False, "name": "Programm", "reel": "PGM", "clip": "", "offset": 0},
    # key: Tastenkürzel als "Ctrl+Alt+Shift+Meta+<KeyboardEvent.code>", leer = keins.
    # key_label: dieselbe Taste so, wie sie beim Lernen auf der Tastatur hieß (nur zur Anzeige).
    "markers": [
        {"label": "Sehr gut", "color": "green", "key": "Digit1", "key_label": "1"},
        {"label": "Schlecht", "color": "red", "key": "Digit2", "key_label": "2"},
        {"label": "Audio-Fehler", "color": "yellow", "key": "Digit3", "key_label": "3"},
        {"label": "Highlight", "color": "blue", "key": "Digit4", "key_label": "4"},
        {"label": "Sonstiges", "color": "purple", "key": "Digit5", "key_label": "5"},
    ],
    "record_fps": "tc",     # Aufnahmeformat der Kameras: "tc" = wie der Timecode, sonst "50", "59.94", "60"
    "record_key": "",       # Tastenkürzel für Aufnahme starten/stoppen, leer = keins
    "record_key_label": "",
}
SESSION_FILE_FORMAT = "edlelch-session"

DEFAULT_SETTINGS = {
    "audio": {"device": None, "channel": 0},
    "rate": "auto",
    "source": {
        "type": "manual",       # manual | atem | tsl | gpio | sim
        "atem_ip": "",
        "atem_me": 0,           # 0 = M/E 1
        "tsl_transport": "udp",  # udp | tcp
        "tsl_protocol": "auto",  # auto | v3.1 | v4.0 | v5.0 (bei TCP fest einstellen)
        "tsl_port": 9800,
        "tsl_tally": 1,         # V3.1: welches Tally (1-4) "auf Sendung" bedeutet
        "tsl_first_address": 0,  # TSL-Adresse, die Eingang 1 entspricht
        "gpio_port": "",        # serieller Anschluss des Arduino, leer = automatisch suchen
        "gpio_baud": 115200,
        "gpio_invert": False,   # True: offener Kontakt bedeutet "auf Sendung"
    },
}


# jumpout/jumpin: Timecode-Sprung während der Aufnahme. jumpout trägt den Stand vor dem Sprung, jumpin den danach.
EVENT_KINDS = ("start", "cut", "stop", "marker", "mixend", "dve", "dveend", "jumpout", "jumpin")


@dataclass
class Event:
    id: int
    session_id: int
    kind: str            # start | cut | stop | marker | mixend | dve | dveend | jumpout | jumpin
    frames: int          # Timecode als Framezahl, ohne Offsets
    rate: str
    clock: str           # locked | freewheel | system | recovered
    wall: float
    input: int | None = None
    marker: int | None = None
    note: str = ""
    frac: float | None = None   # Lage im Timecode-Bild (0 bis unter 1), None bei älteren Ereignissen

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def normalize_config(config: dict) -> dict:
    """Ältere Sessions kennen noch keine Tastenkürzel: Marker n bekommt dann die Taste n."""
    for cam in config.get("cameras", []):
        cam.setdefault("tally", cam.get("input", 0))      # ältere Sessions: Tally-Nummer = Kameranummer
    for i, m in enumerate(config.get("markers", [])):
        if "key" not in m:
            m["key"], m["key_label"] = (f"Digit{i + 1}", str(i + 1)) if i < 9 else ("", "")
        m.setdefault("key_label", m["key"])
    return config


def _merge(defaults: dict, value: dict | None) -> dict:
    out = copy.deepcopy(defaults)
    for k, v in (value or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS sessions(
                id INTEGER PRIMARY KEY, name TEXT NOT NULL, created REAL NOT NULL, config TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, kind TEXT NOT NULL,
                frames INTEGER NOT NULL, rate TEXT NOT NULL, clock TEXT NOT NULL, wall REAL NOT NULL,
                input INTEGER, marker INTEGER, note TEXT NOT NULL DEFAULT '', deleted INTEGER NOT NULL DEFAULT 0);
            CREATE INDEX IF NOT EXISTS events_session ON events(session_id, id);
            CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS users(
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, role TEXT NOT NULL,
                pwhash TEXT NOT NULL, created REAL NOT NULL);
        """)
        # Datenbanken aus Version 0.1 und 0.2 kennen die Lage im Bild noch nicht
        if "frac" not in {row["name"] for row in self._db.execute("PRAGMA table_info(events)")}:
            self._db.execute("ALTER TABLE events ADD COLUMN frac REAL")

    def checkpoint(self) -> None:
        """Alles aus der Begleitdatei (-wal) in die Datenbankdatei zurückschreiben.

        Danach steckt der ganze Stand in der einen .sqlite-Datei, die sich allein kopieren lässt.
        """
        with self._lock:
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        with self._lock:
            try:
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._db.close()

    # ---- Schlüssel/Wert ---------------------------------------------------
    def kv_get(self, key: str, default=None):
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def kv_set(self, key: str, value) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))

    def settings(self) -> dict:
        return _merge(DEFAULT_SETTINGS, self.kv_get("settings"))

    def save_settings(self, settings: dict) -> dict:
        merged = _merge(DEFAULT_SETTINGS, settings)
        self.kv_set("settings", merged)
        return merged

    def secret_key(self) -> str:
        """Schlüssel, mit dem die Web-App ihre Anmelde-Cookies signiert. Entsteht beim ersten Start."""
        key = self.kv_get("secret_key")
        if not key:
            key = secrets.token_hex(32)
            self.kv_set("secret_key", key)
        return key

    # ---- Nutzer der Web-App (Passwörter nur als Hash) -----------------------
    def users(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT id, name, role, created FROM users ORDER BY name COLLATE NOCASE").fetchall()
        return [dict(r) for r in rows]

    def user(self, user_id: int | None = None, name: str | None = None) -> dict | None:
        """Ein Nutzer samt Passwort-Hash, gesucht über Nummer oder Name."""
        with self._lock:
            if user_id is not None:
                row = self._db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            else:
                row = self._db.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def add_user(self, name: str, role: str, pwhash: str) -> int:
        with self._lock:
            try:
                cur = self._db.execute("INSERT INTO users(name, role, pwhash, created) VALUES(?,?,?,?)",
                                       (name, role, pwhash, time.time()))
            except sqlite3.IntegrityError:
                raise ValueError(f"Den Nutzer „{name}“ gibt es schon") from None
            return int(cur.lastrowid)

    def update_user(self, user_id: int, name: str | None = None, role: str | None = None,
                    pwhash: str | None = None) -> None:
        with self._lock:
            try:
                for column, value in (("name", name), ("role", role), ("pwhash", pwhash)):
                    if value is not None:
                        self._db.execute(f"UPDATE users SET {column}=? WHERE id=?", (value, user_id))
            except sqlite3.IntegrityError:
                raise ValueError(f"Den Nutzer „{name}“ gibt es schon") from None

    def delete_user(self, user_id: int) -> None:
        with self._lock:
            self._db.execute("DELETE FROM users WHERE id=?", (user_id,))

    # ---- Sessions ---------------------------------------------------------
    def sessions(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT s.id, s.name, s.created, "
                "(SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.deleted=0 AND e.kind='cut') AS cuts, "
                "(SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.deleted=0 AND e.kind='marker') AS markers, "
                "(SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.deleted=0 AND e.kind='start') AS takes, "
                "(SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.deleted=0 AND e.kind='stop' "
                " AND e.clock='recovered') AS recovered, "
                "(SELECT MAX(e.wall) FROM events e WHERE e.session_id=s.id) AS last, "
                "(SELECT e.rate FROM events e WHERE e.session_id=s.id ORDER BY e.id LIMIT 1) AS rate "
                "FROM sessions s ORDER BY s.id DESC").fetchall()
        return [dict(r) for r in rows]

    def create_session(self, name: str, config: dict | None = None, created: float | None = None) -> int:
        cfg = _merge(DEFAULT_CONFIG, config)
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO sessions(name, created, config) VALUES(?, ?, ?)",
                (name, created or time.time(), json.dumps(cfg)))
            return int(cur.lastrowid)

    def delete_session(self, session_id: int) -> None:
        with self._lock:
            self._db.execute("BEGIN")
            self._db.execute("DELETE FROM events WHERE session_id=?", (session_id,))
            self._db.execute("DELETE FROM sessions WHERE id=?", (session_id,))
            self._db.execute("COMMIT")

    # ---- Session als Datei ------------------------------------------------
    def dump_session(self, session_id: int) -> dict:
        """Eine Session vollständig als Daten: Name, Einrichtung und alle Ereignisse."""
        session = self.session(session_id)
        if session is None:
            raise KeyError(session_id)
        events = [{k: v for k, v in e.to_dict().items() if k not in ("id", "session_id")}
                  for e in self.events(session_id)]
        return {"format": SESSION_FILE_FORMAT, "version": 1, "name": session["name"],
                "created": session["created"], "config": session["config"], "events": events}

    def load_session(self, data: dict, name: str | None = None) -> int:
        """Gegenstück zu dump_session: legt eine neue Session an und gibt ihre Nummer zurück."""
        if not isinstance(data, dict) or data.get("format") != SESSION_FILE_FORMAT:
            raise ValueError("Das ist keine Session-Datei von EDL-Elch")
        if int(data.get("version", 0)) != 1:
            raise ValueError("Die Session-Datei stammt aus einer neueren Version von EDL-Elch")
        rows = []
        for e in data.get("events", []):
            if e.get("kind") not in EVENT_KINDS:
                raise ValueError(f"Unbekanntes Ereignis in der Session-Datei: {e.get('kind')!r}")
            frac = e.get("frac")
            rows.append((e["kind"], int(e["frames"]), str(e["rate"]), str(e.get("clock", "")),
                         float(e.get("wall", 0.0)), e.get("input"), e.get("marker"), str(e.get("note", "")),
                         None if frac is None else float(frac)))
        sid = self.create_session(str(name or data.get("name") or "Session"), data.get("config"),
                                  created=float(data.get("created") or time.time()))
        with self._lock:
            self._db.execute("BEGIN")
            self._db.executemany(
                "INSERT INTO events(session_id, kind, frames, rate, clock, wall, input, marker, note, frac) "
                f"VALUES({sid},?,?,?,?,?,?,?,?,?)", rows)
            self._db.execute("COMMIT")
        return sid

    def session(self, session_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["config"] = normalize_config(_merge(DEFAULT_CONFIG, json.loads(d["config"])))
        return d

    def update_session(self, session_id: int, name: str | None = None, config: dict | None = None) -> None:
        with self._lock:
            if name is not None:
                self._db.execute("UPDATE sessions SET name=? WHERE id=?", (name, session_id))
            if config is not None:
                self._db.execute("UPDATE sessions SET config=? WHERE id=?", (json.dumps(config), session_id))

    # ---- Ereignisse -------------------------------------------------------
    def add_event(self, session_id: int, kind: str, frames: int, rate: str, clock: str,
                  input: int | None = None, marker: int | None = None, note: str = "",
                  frac: float | None = None) -> Event:
        wall = time.time()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO events(session_id, kind, frames, rate, clock, wall, input, marker, note, frac) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (session_id, kind, int(frames), rate, clock, wall, input, marker, note, frac))
            return Event(int(cur.lastrowid), session_id, kind, int(frames), rate, clock, wall, input, marker,
                         note, frac)

    def events(self, session_id: int) -> list[Event]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, session_id, kind, frames, rate, clock, wall, input, marker, note, frac "
                "FROM events WHERE session_id=? AND deleted=0 ORDER BY id", (session_id,)).fetchall()
        return [Event(**dict(r)) for r in rows]

    def event(self, event_id: int) -> Event | None:
        with self._lock:
            row = self._db.execute(
                "SELECT id, session_id, kind, frames, rate, clock, wall, input, marker, note, frac "
                "FROM events WHERE id=? AND deleted=0", (event_id,)).fetchone()
        return Event(**dict(row)) if row else None

    def delete_event(self, event_id: int) -> None:
        with self._lock:
            self._db.execute("UPDATE events SET deleted=1 WHERE id=?", (event_id,))

    def set_note(self, event_id: int, note: str) -> None:
        with self._lock:
            self._db.execute("UPDATE events SET note=? WHERE id=?", (note, event_id))
