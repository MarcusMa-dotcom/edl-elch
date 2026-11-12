"""Engine: verbindet Master-Clock, Quellen und Speicher und hält den Laufzeitzustand."""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path

from . import export
from .clock import MasterClock, Reading
from .ltc.audio import LTCReader
from .sources import Source, make_source
from .store import Store
from .timecode import DEFAULT_RATE, RATES, frames_to_tc
from .timeline import build_timeline


class Engine:
    def __init__(self, data_dir: Path, audio: bool = True):
        self.data_dir = Path(data_dir)
        self.store = Store(self.data_dir / "edlelch.sqlite")
        self.clock = MasterClock()
        self.reader = LTCReader(self.clock)
        self._lock = threading.RLock()
        self._audio = audio
        self.rev = 0                       # zählt jede Änderung, die die Oberfläche neu laden muss
        self.recording = False
        self.program: int | None = None    # was die Quelle gerade als Programm meldet
        self._rate = DEFAULT_RATE          # Bildrate der laufenden Aufnahme
        self.source: Source | None = None
        self.program_log: deque = deque(maxlen=500)   # jeder gemeldete Programmwechsel mit Herkunft
        self._stop = threading.Event()

        sessions = self.store.sessions()
        if sessions:
            self.session_id = int(self.store.kv_get("active_session", sessions[0]["id"]))
            if self.store.session(self.session_id) is None:
                self.session_id = sessions[0]["id"]
        else:
            self.session_id = self.store.create_session(time.strftime("Produktion %d.%m.%Y"))
        self.store.kv_set("active_session", self.session_id)
        self._recover()
        self.apply_settings()
        threading.Thread(target=self._heartbeat, name="heartbeat", daemon=True).start()

    # ---- Start, Ende, Wiederanlauf -----------------------------------------
    def shutdown(self) -> None:
        if self.recording:
            self.stop_recording()
        self._stop.set()
        if self.source:
            self.source.stop()
        self.reader.stop()
        self.store.close()

    def _recover(self) -> None:
        """Nach Absturz oder Stromausfall offene Aufnahmen sauber abschließen."""
        hb = self.store.kv_get("heartbeat") or {}
        for s in self.store.sessions():
            events = [e for e in self.store.events(s["id"]) if e.kind in ("start", "cut", "stop")]
            if events and events[-1].kind != "stop":
                last = events[-1]
                frames = hb["frames"] if hb.get("session") == s["id"] else last.frames
                self.store.add_event(s["id"], "stop", frames, last.rate, "recovered")

    def _heartbeat(self) -> None:
        while not self._stop.wait(1.0):
            if self.recording:
                r = self.clock.read()
                self.store.kv_set("heartbeat", {"session": self.session_id, "frames": r.frames})

    # ---- Einstellungen -----------------------------------------------------
    def settings(self) -> dict:
        return self.store.settings()

    def save_settings(self, settings: dict) -> dict:
        saved = self.store.save_settings(settings)
        self.apply_settings()
        return saved

    def apply_settings(self) -> None:
        s = self.store.settings()
        forced = RATES.get(s.get("rate", "auto"))
        with self._lock:
            self.reader.forced_rate = forced
            self.clock.fallback_rate = forced or DEFAULT_RATE
            if self._audio:
                self.clock.reset()
                self.reader.start(s["audio"].get("device"), int(s["audio"].get("channel", 0)))
            if self.source:
                self.source.stop()
            self.program = None if s["source"]["type"] != "manual" else self.program
            self.source = make_source(s, self.on_program, self._camera_inputs, self.on_signal)
            self.source.start()
            self.rev += 1

    def _camera_inputs(self) -> list[int]:
        return [int(c["input"]) for c in self.config().get("cameras", [])]

    # ---- Sessions ----------------------------------------------------------
    def config(self) -> dict:
        return self.store.session(self.session_id)["config"]

    def save_config(self, config: dict, name: str | None = None) -> None:
        cams = []
        for c in config.get("cameras", []):
            cams.append({
                "input": int(c.get("input", 0)), "name": str(c.get("name", "")).strip(),
                "reel": re.sub(r"\s+", "_", str(c.get("reel", "")).strip()),
                "clip": str(c.get("clip", "")).strip(), "offset": int(c.get("offset", 0) or 0)})
        clean = {
            "global_offset": int(config.get("global_offset", 0) or 0),
            "mix_min_frames": max(1, int(config.get("mix_min_frames", 2) or 2)),
            "mix_max_seconds": max(0.0, float(config.get("mix_max_seconds", 10) or 0)),
            "cameras": cams,
            "markers": [{"label": str(m.get("label", "")).strip() or f"Marker {i + 1}",
                         "color": m.get("color", "blue")}
                        for i, m in enumerate(config.get("markers", [])[:5])],
        }
        with self._lock:
            self.store.update_session(self.session_id, name=name, config=clean)
            self.store.kv_set("template", clean)
            self.rev += 1

    def new_session(self, name: str) -> int:
        with self._lock:
            if self.recording:
                raise RuntimeError("Aufnahme läuft")
            template = self.store.kv_get("template") or self.config()
            self.session_id = self.store.create_session(name.strip() or time.strftime("Produktion %d.%m.%Y %H:%M"), template)
            self.store.kv_set("active_session", self.session_id)
            self.rev += 1
            return self.session_id

    def select_session(self, session_id: int) -> None:
        with self._lock:
            if self.recording:
                raise RuntimeError("Aufnahme läuft")
            if self.store.session(session_id) is None:
                raise KeyError(session_id)
            self.session_id = session_id
            self.store.kv_set("active_session", session_id)
            self.rev += 1

    # ---- Ereignisse --------------------------------------------------------
    def _read(self, t: float | None) -> Reading:
        r = self.clock.read(t)
        if self.recording and r.rate != self._rate:
            # Bildrate innerhalb einer Aufnahme nicht wechseln
            return Reading(r.frames % self._rate.day_frames, self._rate, r.state)
        return r

    def start_recording(self) -> None:
        with self._lock:
            if self.recording:
                return
            r = self.clock.read()
            events = self.store.events(self.session_id)
            if events and RATES.get(events[0].rate) and RATES[events[0].rate] != r.rate:
                raise RuntimeError(
                    f"Diese Session wurde mit {RATES[events[0].rate].label} begonnen, "
                    f"der Timecode läuft jetzt mit {r.rate.label}. Bitte eine neue Session anlegen.")
            self._rate = r.rate
            self.recording = True
            self.store.add_event(self.session_id, "start", r.frames, r.rate.key, r.state, input=self.program)
            self.rev += 1

    def stop_recording(self) -> None:
        with self._lock:
            if not self.recording:
                return
            r = self._read(None)
            self.store.add_event(self.session_id, "stop", r.frames, r.rate.key, r.state)
            self.recording = False
            self.rev += 1
            self.store.checkpoint()      # Stand liegt jetzt vollständig in der .sqlite-Datei

    def on_program(self, input_id: int, t: float | None = None, origin: str = "") -> None:
        """Von den Quellen aufgerufen: Das Programm zeigt jetzt Eingang input_id."""
        if t is None:
            t = time.monotonic()
        with self._lock:
            if input_id == self.program:
                return
            self.program = input_id
            self.program_log.append({"wall": time.time(), "tc": self._read(t).text, "input": input_id,
                                     "origin": origin or (self.source.label if self.source else "")})
            if self.recording:
                r = self._read(t)
                self.store.add_event(self.session_id, "cut", r.frames, r.rate.key, r.state, input=input_id)
            self.rev += 1

    def on_signal(self, kind: str, t: float | None = None, input_id: int | None = None, note: str = "") -> None:
        """Von den Quellen: Ende einer Blende ("mixend") oder DVE-Effekt ("dve", "dveend")."""
        if kind not in ("mixend", "dve", "dveend"):
            return
        if t is None:
            t = time.monotonic()
        with self._lock:
            if not self.recording or (kind == "mixend" and input_id != self.program):
                return
            r = self._read(t)
            self.store.add_event(self.session_id, kind, r.frames, r.rate.key, r.state, input=input_id, note=note)
            self.rev += 1

    def add_marker(self, index: int, note: str = "", t: float | None = None) -> dict:
        if t is None:
            t = time.monotonic()
        with self._lock:
            if not self.recording:
                raise RuntimeError("Marker werden nur während der Aufnahme gesetzt")
            if not 0 <= index < len(self.config()["markers"]):
                raise ValueError("Unbekannter Marker")
            r = self._read(t)
            ev = self.store.add_event(self.session_id, "marker", r.frames, r.rate.key, r.state,
                                      marker=index, note=note)
            self.rev += 1
            return {"id": ev.id, "tc": frames_to_tc(r.frames, r.rate)}

    def delete_event(self, event_id: int) -> None:
        with self._lock:
            self.store.delete_event(event_id)
            self.rev += 1

    def set_note(self, event_id: int, note: str) -> None:
        with self._lock:
            self.store.set_note(event_id, note)
            self.rev += 1

    # ---- Abfragen ----------------------------------------------------------
    def timeline(self, session_id: int | None = None):
        sid = session_id or self.session_id
        session = self.store.session(sid)
        if session is None:
            raise KeyError(sid)
        now = self._read(None).frames if (self.recording and sid == self.session_id) else None
        return session, build_timeline(self.store.events(sid), session["config"], now)

    def state(self) -> dict:
        """Kleiner Zustand für die laufende Anzeige (mehrmals pro Sekunde)."""
        r = self._read(None)
        return {
            "tc": r.text, "clock": r.state, "rate": r.rate.key, "rate_label": r.rate.label,
            "recording": self.recording, "program": self.program, "rev": self.rev,
            "session": self.session_id,
            "ltc": {**self.reader.status(), "jumps": self.clock.jumps},
            "source": self.source.status() if self.source else {},
        }

    def detail(self) -> dict:
        """Alles, was die Oberfläche nach einer Änderung neu lädt."""
        session, tl = self.timeline()
        tc = tl.tc
        clips = [{**asdict(c), "rec_in_tc": tc(c.rec_in), "rec_out_tc": tc(c.rec_out),
                  "src_in_tc": tc(c.src_in), "duration_tc": tc(c.duration)} for c in tl.clips]
        markers = [{**asdict(m), "tc": tc(m.frames)} for m in tl.markers]
        return {
            "session": {"id": session["id"], "name": session["name"]},
            "config": session["config"], "settings": self.settings(),
            "clips": clips, "markers": markers, "sessions": self.store.sessions(),
            "export_dir": str(self.data_dir / "exports"),
            "formats": [{"key": k, **{x: v[x] for x in ("label", "ext", "nle")}} for k, v in export.FORMATS.items()],
        }

    # ---- Export ------------------------------------------------------------
    def export(self, fmt: str, session_id: int | None = None) -> tuple[str, str]:
        session, tl = self.timeline(session_id)
        return export.render(fmt, session["name"], tl)

    def export_all(self, session_id: int | None = None) -> list[str]:
        session, tl = self.timeline(session_id)
        folder = self.data_dir / "exports" / export.safe_name(session["name"])
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        for fmt in export.FORMATS:
            filename, text = export.render(fmt, session["name"], tl)
            path = folder / filename
            path.write_text(text, encoding="utf-8", newline="")
            paths.append(str(path))
        return paths
