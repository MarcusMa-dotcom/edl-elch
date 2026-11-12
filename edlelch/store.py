"""Dauerhafte Ablage in SQLite.

Jedes Ereignis wird sofort mit eigenem Commit geschrieben (WAL, synchronous=FULL),
damit bei Stromausfall höchstens das gerade laufende Ereignis fehlt.
"""
from __future__ import annotations

import copy
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CONFIG = {
    "global_offset": 0,     # Frames, wirkt auf alle Schnitte (Laufzeit Mischer -> Logger)
    "mix_min_frames": 2,    # zwei Kameras kürzer rot als das: harter Schnitt
    "mix_max_seconds": 10,  # länger als das: keine Blende, sondern Hinweis-Marker (0 = keine Grenze)
    "cameras": [
        {"input": i, "name": f"Kamera {i}", "reel": f"CAM{i}", "clip": "", "offset": 0}
        for i in range(1, 9)
    ],
    "markers": [
        {"label": "Sehr gut", "color": "green"},
        {"label": "Schlecht", "color": "red"},
        {"label": "Audio-Fehler", "color": "yellow"},
        {"label": "Highlight", "color": "blue"},
        {"label": "Sonstiges", "color": "purple"},
    ],
}

DEFAULT_SETTINGS = {
    "audio": {"device": None, "channel": 0},
    "rate": "auto",
    "source": {
        "type": "manual",       # manual | atem | tsl | sim
        "atem_ip": "",
        "atem_me": 0,           # 0 = M/E 1
        "tsl_transport": "udp",  # udp | tcp
        "tsl_protocol": "auto",  # auto | v3.1 | v4.0 | v5.0 (bei TCP fest einstellen)
        "tsl_port": 9800,
        "tsl_tally": 1,         # V3.1: welches Tally (1-4) "auf Sendung" bedeutet
        "tsl_first_address": 0,  # TSL-Adresse, die Eingang 1 entspricht
    },
}


@dataclass
class Event:
    id: int
    session_id: int
    kind: str            # start | cut | stop | marker | mixend | dve | dveend
    frames: int          # Timecode als Framezahl, ohne Offsets
    rate: str
    clock: str           # locked | freewheel | system | recovered
    wall: float
    input: int | None = None
    marker: int | None = None
    note: str = ""

    def to_dict(self) -> dict:
        return dict(self.__dict__)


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
        """)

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

    # ---- Sessions ---------------------------------------------------------
    def sessions(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT s.id, s.name, s.created, "
                "(SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.deleted=0 AND e.kind='cut') AS cuts, "
                "(SELECT COUNT(*) FROM events e WHERE e.session_id=s.id AND e.deleted=0 AND e.kind='marker') AS markers "
                "FROM sessions s ORDER BY s.id DESC").fetchall()
        return [dict(r) for r in rows]

    def create_session(self, name: str, config: dict | None = None) -> int:
        cfg = _merge(DEFAULT_CONFIG, config)
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO sessions(name, created, config) VALUES(?, ?, ?)",
                (name, time.time(), json.dumps(cfg)))
            return int(cur.lastrowid)

    def session(self, session_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["config"] = _merge(DEFAULT_CONFIG, json.loads(d["config"]))
        return d

    def update_session(self, session_id: int, name: str | None = None, config: dict | None = None) -> None:
        with self._lock:
            if name is not None:
                self._db.execute("UPDATE sessions SET name=? WHERE id=?", (name, session_id))
            if config is not None:
                self._db.execute("UPDATE sessions SET config=? WHERE id=?", (json.dumps(config), session_id))

    # ---- Ereignisse -------------------------------------------------------
    def add_event(self, session_id: int, kind: str, frames: int, rate: str, clock: str,
                  input: int | None = None, marker: int | None = None, note: str = "") -> Event:
        wall = time.time()
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO events(session_id, kind, frames, rate, clock, wall, input, marker, note) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (session_id, kind, int(frames), rate, clock, wall, input, marker, note))
            return Event(int(cur.lastrowid), session_id, kind, int(frames), rate, clock, wall, input, marker, note)

    def events(self, session_id: int) -> list[Event]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, session_id, kind, frames, rate, clock, wall, input, marker, note "
                "FROM events WHERE session_id=? AND deleted=0 ORDER BY id", (session_id,)).fetchall()
        return [Event(**dict(r)) for r in rows]

    def delete_event(self, event_id: int) -> None:
        with self._lock:
            self._db.execute("UPDATE events SET deleted=1 WHERE id=?", (event_id,))

    def set_note(self, event_id: int, note: str) -> None:
        with self._lock:
            self._db.execute("UPDATE events SET note=? WHERE id=?", (note, event_id))
