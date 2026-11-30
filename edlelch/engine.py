"""Engine: verbindet Master-Clock, Quellen und Speicher und hält den Laufzeitzustand."""
from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path

from . import __version__, auth, export
from . import log as logfile
from .log import log
from .clock import MasterClock, Reading
from .ltc.audio import LTCReader
from .sources import Source, make_source
from .store import MAX_CAMERAS, PROGRAM_INPUT, Store, normalize_config
from .timecode import DEFAULT_RATE, RATES, RECORD_FORMATS, RECORD_LABELS, frames_to_tc, record_factor
from .timeline import build_timeline, select


class Engine:
    def __init__(self, data_dir: Path, audio: bool = True):
        self.data_dir = Path(data_dir)
        self.log_dir = logfile.setup(self.data_dir)
        log.info("EDL-Elch %s startet, Datenordner %s", __version__, self.data_dir)
        self.store = Store(self.data_dir / "edlelch.sqlite")
        self.clock = MasterClock()
        self.clock.on_jump = self.on_tc_jump
        self.jump_alerts: list[dict] = []      # Timecode-Sprünge, die in der Oberfläche noch nicht bestätigt sind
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
        self.recovered: list[dict] = []    # Aufnahmen, die beim Start nach einem Absturz abgeschlossen wurden
        self._last_toggle = -1e9
        self.web = {"host": "127.0.0.1", "port": 8765}     # worauf die Web-App gerade lauscht (setzt __main__)

        sessions = self.store.sessions()
        if sessions:
            self.session_id = int(self.store.kv_get("active_session", sessions[0]["id"]))
            if self.store.session(self.session_id) is None:
                self.session_id = sessions[0]["id"]
        else:
            self.session_id = self.store.create_session(time.strftime("Produktion %d.%m.%Y"))
        self.store.kv_set("active_session", self.session_id)
        self._record_fps = self.config().get("record_fps", "tc")
        self._tally: dict[int, int] = {}       # Tally-Nummer der Quelle -> Kamera der geöffneten Session
        self._fallback = False                 # ohne Kamera auf Sendung auf den Programm-Feed schneiden
        self._cache_session()
        self._access = {"enabled": False, "http_control": True, **(self.store.kv_get("network") or {})}
        self._seen: dict = {}              # letzter protokollierter Zustand von Uhr und Quelle
        log.info("Geöffnete Session: „%s“ (Nr. %s), %s Sessions vorhanden",
                 self.store.session(self.session_id)["name"], self.session_id, len(self.store.sessions()))
        self._recover()
        self.apply_settings()
        self._watch()                      # Anfangszustand von Timecode und Quelle ins Protokoll
        threading.Thread(target=self._heartbeat, name="heartbeat", daemon=True).start()

    # ---- Start, Ende, Wiederanlauf -----------------------------------------
    def shutdown(self) -> None:
        with self._lock:
            if self._stop.is_set():      # schon beendet
                return
            self._stop.set()
        log.info("EDL-Elch wird beendet%s", ", die laufende Aufnahme wird abgeschlossen" if self.recording else "")
        if self.recording:
            self.stop_recording()
        if self.source:
            self.source.stop()
        self.reader.stop()
        self.store.close()

    def _recover(self) -> None:
        """Nach Absturz oder Stromausfall offene Aufnahmen sauber abschließen."""
        hb = self.store.kv_get("heartbeat") or {}
        for s in self.store.sessions():
            events = self.store.events(s["id"])
            takes = [e for e in events if e.kind in ("start", "cut", "stop")]
            if takes and takes[-1].kind != "stop":
                # Ende der Aufnahme: der letzte Herzschlag (höchstens eine Sekunde alt). Kam danach noch
                # ein Ereignis, dann ein Bild nach diesem, damit ein Schnitt kurz vor dem Absturz als
                # Clip erhalten bleibt und nicht mit der Länge null wegfällt.
                frames = max(e.frames for e in events[events.index([e for e in takes if e.kind == "start"][-1]):]) + 1
                if hb.get("session") == s["id"] and hb["frames"] > frames:
                    frames = hb["frames"]
                rate = takes[-1].rate
                self.store.add_event(s["id"], "stop", frames, rate, "recovered")
                self.recovered.append({"id": s["id"], "name": s["name"],
                                       "tc": frames_to_tc(frames, RATES.get(rate, DEFAULT_RATE))})
                log.warning("Beim letzten Mal nicht sauber beendet: Aufnahme in „%s“ bei %s abgeschlossen, "
                            "%s Ereignisse vorhanden", s["name"], self.recovered[-1]["tc"], len(events))
        if self.recovered:
            self.store.checkpoint()

    def dismiss_recovered(self) -> None:
        with self._lock:
            self.recovered = []
            self.rev += 1

    def _heartbeat(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self._watch()
                if self.recording:
                    r = self.clock.read()
                    self.store.kv_set("heartbeat", {"session": self.session_id, "frames": r.frames})
            except Exception:
                log.exception("Fehler in der Überwachung")

    def _watch(self) -> None:
        """Einmal pro Sekunde: Änderungen an Timecode, Audio-Eingang und Quelle ins Protokoll schreiben."""
        r = self.clock.read()
        ltc = self.reader.status()
        now = {"uhr": (r.state, r.rate.key), "sprünge": self.clock.jumps, "audio": ltc.get("error"),
               "quelle": bool(self.source and self.source.connected)}
        old, self._seen = self._seen, now
        if now["uhr"] != old.get("uhr"):
            text = {"locked": "LTC verriegelt", "freewheel": "LTC fehlt, Uhr läuft im Freilauf weiter",
                    "system": "kein LTC, Rechnerzeit"}[r.state]
            (log.info if r.state == "locked" or not old else log.warning)(
                "Timecode: %s, %s, Stand %s%s", text, r.rate.label, r.text,
                " (Aufnahme läuft)" if self.recording else "")
        if now["sprünge"] != old.get("sprünge", 0):
            log.warning("Timecode ist gesprungen (insgesamt %s Sprünge), neuer Stand %s", now["sprünge"], r.text)
        if now["audio"] != old.get("audio"):
            if now["audio"]:
                log.error("Audio-Eingang: %s", now["audio"])
            elif old:
                log.info("Audio-Eingang wieder in Ordnung (%s)", ltc.get("device"))
        if now["quelle"] != old.get("quelle") and self.source:
            (log.info if now["quelle"] else log.warning)(
                "Quelle %s %s: %s", self.source.label, "verbunden" if now["quelle"] else "nicht verbunden",
                self.source.info)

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
            self.source = make_source(s, self.on_program, self._camera_inputs, self.on_signal,
                                      cameras=lambda: self._tally, fallback=lambda: self._fallback)
            self.source.start()
            self._seen.pop("quelle", None)
            self.rev += 1
        src = {k: v for k, v in s["source"].items() if k == "type" or k.startswith(s["source"]["type"])}
        log.info("Einstellungen: Audio-Eingang %s Kanal %s, Bildrate %s, Quelle %s",
                 s["audio"].get("device") or "Standard", int(s["audio"].get("channel", 0)) + 1, s.get("rate"), src)

    def _camera_inputs(self) -> list[int]:
        return [int(c["input"]) for c in self.config().get("cameras", [])]

    def _cache_session(self) -> None:
        """Was die Quellen bei jeder Meldung brauchen, aus der geöffneten Session bereitlegen."""
        config = self.config()
        self._record_fps = config.get("record_fps", "tc")
        self._tally = {int(c.get("tally", c["input"])): int(c["input"]) for c in config.get("cameras", [])}
        self._fallback = bool((config.get("program") or {}).get("enabled"))

    # ---- Sessions ----------------------------------------------------------
    def config(self) -> dict:
        return self.store.session(self.session_id)["config"]

    def save_config(self, config: dict, name: str | None = None) -> None:
        cams, seen, tallies = [], set(), set()
        for c in config.get("cameras", []):
            try:
                number = int(c.get("input", 0))
            except (TypeError, ValueError):
                continue
            if not 1 <= number <= MAX_CAMERAS or number in seen:
                continue                   # Kameranummern 1 bis 99, jede nur einmal
            seen.add(number)
            try:
                tally = int(c.get("tally", number))
            except (TypeError, ValueError):
                tally = number
            if tally < 0 or tally in tallies:
                raise ValueError(f"Die Tally-Nummer {tally} ist doppelt vergeben oder ungültig (Kamera {number})")
            tallies.add(tally)
            cams.append({
                "input": number, "tally": tally, "name": str(c.get("name", "")).strip() or f"Kamera {number}",
                "reel": re.sub(r"\s+", "_", str(c.get("reel", "")).strip()) or f"CAM{number}",
                "clip": str(c.get("clip", "")).strip(), "offset": int(c.get("offset", 0) or 0)})
        if not cams:
            raise ValueError("Mindestens eine Kamera ist nötig")
        if len(cams) > MAX_CAMERAS:
            raise ValueError(f"Höchstens {MAX_CAMERAS} Kameras")
        prog = config.get("program") or {}
        clean = {
            "program": {"enabled": bool(prog.get("enabled")), "name": str(prog.get("name", "")).strip() or "Programm",
                        "reel": re.sub(r"\s+", "_", str(prog.get("reel", "")).strip()) or "PGM",
                        "clip": str(prog.get("clip", "")).strip(), "offset": int(prog.get("offset", 0) or 0)},
            "global_offset": int(config.get("global_offset", 0) or 0),
            "mix_min_frames": max(1, int(config.get("mix_min_frames", 2) or 2)),
            "mix_max_seconds": max(0.0, float(config.get("mix_max_seconds", 10) or 0)),
            "cameras": cams,
            "markers": [{"label": str(m.get("label", "")).strip() or f"Marker {i + 1}",
                         "color": m.get("color", "blue"),
                         "key": str(m.get("key", "")).strip(), "key_label": str(m.get("key_label", "")).strip()}
                        for i, m in enumerate(normalize_config({"markers": config.get("markers", [])[:5]})["markers"])],
            "record_fps": config.get("record_fps") if config.get("record_fps") in RECORD_FORMATS else "tc",
            "record_key": str(config.get("record_key", "") or "").strip(),
            "record_key_label": str(config.get("record_key_label", "") or "").strip(),
        }
        # Jede Taste nur einmal: die Aufnahmetaste gewinnt, danach der Marker mit der kleineren Nummer.
        used = {clean["record_key"]} - {""}
        for m in clean["markers"]:
            if m["key"] in used:
                m["key"] = m["key_label"] = ""
            used.add(m["key"])
        with self._lock:
            if name is not None:
                name = name.strip() or None
            self.store.update_session(self.session_id, name=name, config=clean)
            self._cache_session()
            self.rev += 1
        log.info("Einrichtung gespeichert: Session „%s“, %s Kameras, abweichende Tally-Nummern %s, Rückfall auf Programm %s, "
                 "Offsets %s, globaler Offset %s, Aufnahmeformat %s, Tasten %s",
                 name or self.store.session(self.session_id)["name"], len(cams),
                 {c["input"]: c["tally"] for c in cams if c["tally"] != c["input"]} or "keine",
                 "an" if clean["program"]["enabled"] else "aus",
                 {c["input"]: c["offset"] for c in cams if c["offset"]}, clean["global_offset"], clean["record_fps"],
                 [m["key_label"] or "-" for m in clean["markers"]] + [clean["record_key_label"] or "-"])

    def _require_idle(self) -> None:
        if self.recording:
            raise RuntimeError("Die Aufnahme läuft. Erst stoppen, dann die Session wechseln.")

    def _free_name(self, name: str) -> str:
        taken = {s["name"] for s in self.store.sessions()}
        if name not in taken:
            return name
        n = 2
        while f"{name} ({n})" in taken:
            n += 1
        return f"{name} ({n})"

    def _activate(self, session_id: int) -> None:
        self.session_id = session_id
        self.store.kv_set("active_session", session_id)
        self._cache_session()
        self.rev += 1

    def new_session(self, name: str) -> int:
        """Neue, leere Session mit Kameras, Offsets, Markern und Tasten der aktuellen."""
        with self._lock:
            self._require_idle()
            name = self._free_name(name.strip() or time.strftime("Produktion %d.%m.%Y %H:%M"))
            self._activate(self.store.create_session(name, self.config()))
            log.info("Neue Session „%s“ (Nr. %s) angelegt und geöffnet", name, self.session_id)
            return self.session_id

    def select_session(self, session_id: int) -> None:
        with self._lock:
            if session_id == self.session_id:
                return
            self._require_idle()
            target = self.store.session(session_id)
            if target is None:
                raise KeyError(session_id)
            self._activate(session_id)
            log.info("Session „%s“ (Nr. %s) geöffnet", target["name"], session_id)

    def rename_session(self, session_id: int, name: str) -> None:
        with self._lock:
            if self.store.session(session_id) is None:
                raise KeyError(session_id)
            if not name.strip():
                raise ValueError("Der Name darf nicht leer sein")
            self.store.update_session(session_id, name=name.strip())
            self.rev += 1
            log.info("Session Nr. %s heißt jetzt „%s“", session_id, name.strip())

    def session_file(self, session_id: int | None = None) -> tuple[str, str]:
        """Die Session als Datei (Name, Inhalt): Einrichtung und alle Ereignisse, zum Sichern und Weitergeben."""
        data = self.store.dump_session(session_id or self.session_id)
        return export.safe_name(data["name"]) + ".edlelch.json", json.dumps(data, ensure_ascii=False, indent=1)

    def backup_session(self, session_id: int | None = None, folder: str = "sessions") -> str:
        """Session-Datei in den Datenordner schreiben. Gibt den Pfad zurück."""
        filename, text = self.session_file(session_id)
        target = self.data_dir / folder
        target.mkdir(parents=True, exist_ok=True)
        path = target / filename
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)                    # nie eine halb geschriebene Datei hinterlassen
        return str(path)

    def import_session(self, data: dict, open_it: bool = True) -> int:
        """Session aus einer Session-Datei anlegen. Bestehende Sessions bleiben unberührt."""
        with self._lock:
            if open_it:
                self._require_idle()
            name = self._free_name(str(data.get("name") or "Session") if isinstance(data, dict) else "Session")
            sid = self.store.load_session(data, name)
            if open_it:
                self._activate(sid)
            self.rev += 1
            log.info("Session „%s“ (Nr. %s) aus Datei geladen, %s Ereignisse%s", name, sid,
                     len(data.get("events", [])), ", geöffnet" if open_it else "")
            return sid

    def delete_session(self, session_id: int) -> str:
        """Session löschen. Vorher geht sie als Datei in den Ordner „Papierkorb“ im Datenordner."""
        with self._lock:
            if self.store.session(session_id) is None:
                raise KeyError(session_id)
            if session_id == self.session_id:
                self._require_idle()
            path = self.backup_session(session_id, "Papierkorb")
            log.warning("Session „%s“ (Nr. %s) gelöscht, Sicherung: %s",
                        self.store.session(session_id)["name"], session_id, path)
            self.store.delete_session(session_id)
            if session_id == self.session_id:
                rest = self.store.sessions()
                self._activate(rest[0]["id"] if rest else
                               self.store.create_session(time.strftime("Produktion %d.%m.%Y %H:%M")))
            self.rev += 1
            return path

    # ---- Ereignisse --------------------------------------------------------
    def _read(self, t: float | None) -> Reading:
        r = self.clock.read(t)
        if self.recording and r.rate != self._rate:
            # Bildrate innerhalb einer Aufnahme nicht wechseln
            return Reading(r.frames % self._rate.day_frames, self._rate, r.state, r.frac)
        return r

    def toggle_recording(self) -> bool:
        """Umschalten für Steuerungen, die nur eine Adresse kennen (Stream Deck).

        Ein zweites Umschalten innerhalb einer halben Sekunde wird übergangen, damit ein doppelt
        gesendeter Tastendruck die Aufnahme nicht sofort wieder beendet. Gibt zurück, ob umgeschaltet wurde.
        """
        with self._lock:
            now = time.monotonic()
            if now - self._last_toggle < 0.5:
                log.warning("Umschalten der Aufnahme übergangen: zweiter Aufruf nach %.0f ms",
                            (now - self._last_toggle) * 1000)
                return False
            self._last_toggle = now
            if self.recording:
                self.stop_recording()
            else:
                self.start_recording()
            return True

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
            problem = record_factor(self.config().get("record_fps", "tc"), r.rate)[1]
            if problem:
                log.warning("Aufnahme nicht gestartet: %s", problem)
                raise RuntimeError(problem + " Das Aufnahmeformat steht unter „Einrichtung“.")
            if self.program is None and self._fallback:
                self.program = PROGRAM_INPUT       # noch keine Kamera gemeldet: Aufnahme beginnt auf dem Programm
            self._rate = r.rate
            self.recording = True
            self.store.add_event(self.session_id, "start", r.frames, r.rate.key, r.state, input=self.program, frac=r.frac)
            self.store.kv_set("heartbeat", {"session": self.session_id, "frames": r.frames})
            self.rev += 1
            log.info("Aufnahme gestartet bei %s (%s, %s), Session „%s“, Programm auf Eingang %s, Aufnahmeformat %s",
                     r.text, r.rate.label, r.state, self.store.session(self.session_id)["name"], self.program,
                     self._record_fps)

    def stop_recording(self) -> None:
        with self._lock:
            if not self.recording:
                return
            r = self._read(None)
            self.store.add_event(self.session_id, "stop", r.frames, r.rate.key, r.state, frac=r.frac)
            self.recording = False
            self.rev += 1
            self.store.checkpoint()      # Stand liegt jetzt vollständig in der .sqlite-Datei
            events = self.store.events(self.session_id)
            log.info("Aufnahme gestoppt bei %s (%s), Session enthält %s Schnitte und %s Marker", r.text, r.state,
                     sum(1 for e in events if e.kind == "cut"), sum(1 for e in events if e.kind == "marker"))
            try:
                self.backup_session()    # zusätzlich als eigene Datei im Ordner „sessions“
            except OSError as e:
                log.error("Session-Datei nicht geschrieben: %s", e)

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
            r = self._read(t)
            if self.recording:
                self.store.add_event(self.session_id, "cut", r.frames, r.rate.key, r.state, input=input_id, frac=r.frac)
            self.rev += 1
            log.info("Programm: Eingang %s bei %s +%.2f (%s)%s%s", input_id, r.text, r.frac, r.state,
                     ", " + origin if origin else "", "" if self.recording else ", nicht protokolliert: keine Aufnahme")

    def on_tc_jump(self, t: float, old: float, new: float, rate) -> None:
        """Von der Master-Clock: Der anliegende Timecode ist gesprungen (alter und neuer Stand als Framezahl).

        Läuft eine Aufnahme, endet der laufende Clip beim alten Stand und ein neuer Abschnitt beginnt beim
        neuen. Der Sprung wird erst nach drei abweichenden LTC-Bildern erkannt, die Stelle ist also um bis zu
        drei Bilder unscharf.
        """
        day = rate.day_frames
        delta = int(round((new - old + day / 2) % day - day / 2))
        with self._lock:
            recorded = self.recording and rate == self._rate
            if recorded:
                self.store.add_event(self.session_id, "jumpout", int(old) % day, rate.key, "locked",
                                     input=self.program, frac=old % 1.0)
                self.store.add_event(self.session_id, "jumpin", int(new) % day, rate.key, "locked",
                                     input=self.program, frac=new % 1.0)
                self.store.kv_set("heartbeat", {"session": self.session_id, "frames": int(new) % day})
            alert = {"wall": time.time(), "from": frames_to_tc(int(old), rate), "to": frames_to_tc(int(new), rate),
                     "delta_frames": delta, "delta": ("+" if delta >= 0 else "−") + frames_to_tc(abs(delta), rate),
                     "recording": recorded, "session": self.store.session(self.session_id)["name"]}
            self.jump_alerts = (self.jump_alerts + [alert])[-20:]
            self.rev += 1
        log.warning("TIMECODE-SPRUNG von %s auf %s (%s, %s Bilder)%s", alert["from"], alert["to"], alert["delta"], delta,
                    ": Aufnahme läuft, Clip geteilt, neuer Abschnitt beginnt" if recorded else ", keine Aufnahme")

    def dismiss_jumps(self) -> None:
        with self._lock:
            self.jump_alerts = []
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
            self.store.add_event(self.session_id, kind, r.frames, r.rate.key, r.state, input=input_id, note=note, frac=r.frac)
            self.rev += 1
            log.info("%s bei %s +%.2f%s", {"mixend": f"Blende zu Ende auf Eingang {input_id}", "dve": "DVE beginnt",
                                          "dveend": "DVE zu Ende"}[kind], r.text, r.frac, f" ({note})" if note else "")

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
                                      marker=index, note=note, frac=r.frac)
            self.rev += 1
            log.info("Marker %s „%s“ bei %s +%.2f (Nr. %s)%s", index + 1, self.config()["markers"][index]["label"],
                     r.text, r.frac, ev.id, f", Notiz mit {len(note)} Zeichen" if note else "")
            return {"id": ev.id, "tc": frames_to_tc(r.frames, r.rate)}

    def delete_event(self, event_id: int) -> None:
        with self._lock:
            ev = self.store.event(event_id)
            self.store.delete_event(event_id)
            self.rev += 1
            log.info("Ereignis Nr. %s gelöscht (%s)", event_id, ev.kind if ev else "unbekannt")

    def set_note(self, event_id: int, note: str) -> None:
        with self._lock:
            ev = self.store.event(event_id)
            if ev is None or ev.kind != "marker":
                raise KeyError(event_id)
            self.store.set_note(event_id, str(note)[:2000])
            self.rev += 1
            log.info("Notiz an Marker Nr. %s geändert (%s Zeichen)", event_id, len(str(note)[:2000]))

    def set_marker_labels(self, markers: list[dict]) -> None:
        """Bezeichnung und Farbe der Markertypen ändern. Tasten und alles andere bleiben."""
        with self._lock:
            config = self.config()
            for old, new in zip(config["markers"], markers or []):
                label = str(new.get("label", "")).strip()[:60]
                if label:
                    old["label"] = label
                if new.get("color") in ("green", "red", "yellow", "blue", "purple"):
                    old["color"] = new["color"]
            self.store.update_session(self.session_id, config=config)
            self.rev += 1
            log.info("Marker benannt: %s", [m["label"] for m in config["markers"]])

    def editorial(self) -> dict:
        """Was die Redaktionsansicht braucht: Markertypen und die Marker der geöffneten Session."""
        session, tl = self.timeline()
        return {
            "session": {"id": session["id"], "name": session["name"]},
            "types": [{"label": m["label"], "color": m["color"], "key": m.get("key", ""),
                       "key_label": m.get("key_label", "")} for m in session["config"]["markers"]],
            "markers": [{"event_id": m.event_id, "tc": tl.tc(m.frames), "type": m.type, "label": m.label,
                         "color": m.color, "note": m.note, "duration": m.duration} for m in tl.markers],
        }

    # ---- Nutzer der Web-App ------------------------------------------------
    def create_user(self, name: str, role: str, password: str) -> int:
        uid = self.store.add_user(auth.clean_name(name), auth.check_role(role), auth.hash_password(password))
        log.info("Nutzer „%s“ angelegt, Rolle %s", auth.clean_name(name), auth.ROLES[role])
        return uid

    def update_user(self, user_id: int, name: str | None = None, role: str | None = None,
                    password: str | None = None) -> None:
        if self.store.user(user_id) is None:
            raise KeyError(user_id)
        self.store.update_user(user_id,
                               name=auth.clean_name(name) if name is not None else None,
                               role=auth.check_role(role) if role is not None else None,
                               pwhash=auth.hash_password(password) if password else None)
        user = self.store.user(user_id)
        log.info("Nutzer „%s“ geändert: Rolle %s%s", user["name"], auth.ROLES[user["role"]],
                 ", Passwort neu gesetzt" if password else "")

    def delete_user(self, user_id: int) -> None:
        user = self.store.user(user_id)
        if user is None:
            raise KeyError(user_id)
        self.store.delete_user(user_id)
        log.info("Nutzer „%s“ gelöscht", user["name"])

    def check_login(self, name: str, password: str) -> dict | None:
        """Nutzer, wenn Name und Passwort stimmen, sonst None."""
        user = self.store.user(name=" ".join(str(name or "").split()))
        if auth.verify_password(user["pwhash"] if user else None, password):
            return user
        return None

    def network(self) -> dict:
        """Zugriff: Web-App für andere Geräte (enabled) und Steuerung über HTTP-Adressen (http_control)."""
        return {"enabled": bool(self._access["enabled"]), "http_control": bool(self._access["http_control"]),
                "listening": self.web["host"] not in ("127.0.0.1", "localhost", "::1"),
                "port": self.web["port"]}

    def set_network(self, enabled: bool | None = None, http_control: bool | None = None) -> dict:
        if enabled is not None:
            self._access["enabled"] = bool(enabled)
        if http_control is not None:
            self._access["http_control"] = bool(http_control)
        self.store.kv_set("network", {k: self._access[k] for k in ("enabled", "http_control")})
        log.info("Zugriff: Web-App für andere Geräte %s, Steuerung über HTTP-Adressen %s",
                 "an" if self._access["enabled"] else "aus", "an" if self._access["http_control"] else "aus")
        return self.network()

    # ---- Abfragen ----------------------------------------------------------
    def timeline(self, session_id: int | None = None):
        sid = session_id or self.session_id
        session = self.store.session(sid)
        if session is None:
            raise KeyError(sid)
        now = self._read(None) if (self.recording and sid == self.session_id) else None
        return session, build_timeline(self.store.events(sid), session["config"],
                                       now.frames if now else None, now.frac if now else 0.0)

    def state(self) -> dict:
        """Kleiner Zustand für die laufende Anzeige (mehrmals pro Sekunde)."""
        r = self._read(None)
        factor, problem = record_factor(self._record_fps, r.rate)
        return {
            "tc": r.text, "clock": r.state, "rate": r.rate.key, "rate_label": r.rate.label,
            "format": {"record_fps": self._record_fps, "label": RECORD_LABELS.get(self._record_fps, ""),
                       "factor": factor, "problem": problem},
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
            "recovered": self.recovered,
            # Abschnitte mit durchgehendem Timecode und alles, was ein Schnittprogramm stören kann
            "segments": [{**s, "start_tc": tc(s["start"]), "end_tc": tc(s["end"]), "duration_tc": tc(s["duration"])}
                         for s in tl.segments],
            "problems": tl.problems, "jumps": tl.jumps, "jump_alerts": self.jump_alerts,
            # Aufnahmeformat: wie viele Bilder der Aufnahme auf eine Timecode-Nummer kommen
            "format": {"record_fps": session["config"].get("record_fps", "tc"),
                       "label": RECORD_LABELS.get(session["config"].get("record_fps", "tc"), ""),
                       "factor": tl.factor, "rate_label": tl.rate.label, "tc_rate_label": tl.tc_rate.label,
                       "problem": tl.problem,
                       "choices": [{"key": k, "label": RECORD_LABELS[k],
                                    "timecode": [RATES[x].label for x in RECORD_FORMATS.get(k, ())]}
                                   for k in ("tc", *RECORD_FORMATS)]},
            "data_dir": str(self.data_dir), "export_dir": str(self.data_dir / "exports"),
            "formats": [{"key": k, **{x: v[x] for x in ("label", "ext", "nle")},
                         "multicam": k in export.MULTICAM_FORMATS} for k, v in export.FORMATS.items()],
        }

    # ---- Export ------------------------------------------------------------
    def _selection(self, session_id: int | None, segment: int | None, tc_from: str | None, tc_to: str | None):
        """Timeline für den Export: ganze Session, ein Abschnitt und/oder ein Timecode-Bereich."""
        session, tl = self.timeline(session_id)
        tc_from, tc_to = (tc_from or "").strip() or None, (tc_to or "").strip() or None
        tl = select(tl, segment, tc_from, tc_to)
        name = session["name"]
        if segment is not None:
            name += f" Abschnitt {segment}"
        if tc_from or tc_to:
            dots = lambda tc: re.sub(r"[:;]", ".", tc)          # im Dateinamen keine Doppelpunkte
            name += " " + (dots(tc_from) if tc_from else "Anfang") + " bis " + (dots(tc_to) if tc_to else "Ende")
        return session, tl, name

    def export(self, fmt: str, session_id: int | None = None, multicam: bool = False, segment: int | None = None,
               tc_from: str | None = None, tc_to: str | None = None) -> tuple[str, str]:
        session, tl, name = self._selection(session_id, segment, tc_from, tc_to)
        result = export.render(fmt, name, tl, multicam)
        log.info("Export %s%s der Session „%s“%s: %s, %s Clips, %s Marker%s", fmt,
                 " als Multicam-Sequenz" if multicam and fmt in export.MULTICAM_FORMATS else "", session["name"],
                 f" (Auswahl „{name}“)" if name != session["name"] else "",
                 result[0], len(tl.clips), len(tl.markers),
                 f", Hinweise: {len(tl.problems)}" if tl.problems else "")
        return result

    def export_all(self, session_id: int | None = None, multicam: bool = False, segment: int | None = None,
                   tc_from: str | None = None, tc_to: str | None = None) -> list[str]:
        session, tl, name = self._selection(session_id, segment, tc_from, tc_to)
        folder = self.data_dir / "exports" / export.safe_name(session["name"])
        folder.mkdir(parents=True, exist_ok=True)
        paths = []
        # Mit Multicam nur die Formate, die eine Multicam-Sequenz tragen können
        for fmt in (export.MULTICAM_FORMATS if multicam else export.FORMATS):
            filename, text = export.render(fmt, name, tl, multicam)
            path = folder / filename
            path.write_text(text, encoding="utf-8", newline="")
            paths.append(str(path))
        log.info("Alle Exportdateien der Session „%s“ geschrieben nach %s%s", session["name"], folder,
                 ", XML als Multicam-Sequenz" if multicam else "")
        return paths
