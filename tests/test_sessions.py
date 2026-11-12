"""Sessions (anlegen, öffnen, sichern, laden, löschen), Tastenkürzel und Verhalten nach einem Absturz."""
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from edlelch.engine import Engine
from edlelch.store import Store

ROOT = Path(__file__).parent.parent


@pytest.fixture
def engine(tmp_path):
    e = Engine(tmp_path, audio=False)
    yield e
    e.shutdown()


def record(e, cuts=(1, 2, 3), marker=True):
    e.on_program(cuts[0])
    e.start_recording()
    for c in cuts[1:]:
        time.sleep(0.12)
        e.on_program(c)
    if marker:
        e.add_marker(0, "Notiz")
    time.sleep(0.12)
    e.stop_recording()


# ---- Tastenkürzel ----------------------------------------------------------
def test_marker_keys_default_to_digits_and_are_saved(engine):
    cfg = engine.config()
    assert [m["key"] for m in cfg["markers"]] == ["Digit1", "Digit2", "Digit3", "Digit4", "Digit5"]
    assert cfg["record_key"] == ""
    cfg["markers"][0].update(key="F13", key_label="F13")
    cfg["markers"][1].update(key="Ctrl+Alt+KeyM", key_label="Ctrl+Option+M")
    cfg["record_key"], cfg["record_key_label"] = "F19", "F19"
    engine.save_config(cfg)
    saved = engine.config()
    assert saved["markers"][0]["key"] == "F13" and saved["markers"][1]["key_label"] == "Ctrl+Option+M"
    assert saved["record_key"] == "F19"


def test_a_key_is_only_used_once(engine):
    cfg = engine.config()
    cfg["record_key"] = "Digit2"
    cfg["markers"][3]["key"] = "Digit1"            # doppelt mit Marker 1
    engine.save_config(cfg)
    keys = [m["key"] for m in engine.config()["markers"]]
    assert keys == ["Digit1", "", "Digit3", "", "Digit5"] and engine.config()["record_key"] == "Digit2"


def test_sessions_from_before_the_keys_get_the_digits(tmp_path):
    s = Store(tmp_path / "edlelch.sqlite")
    sid = s.create_session("Alt")
    s._db.execute("UPDATE sessions SET config=? WHERE id=?", (json.dumps(
        {"markers": [{"label": "Gut", "color": "green"}, {"label": "Schlecht", "color": "red"}]}), sid))
    markers = s.session(sid)["config"]["markers"]
    assert [(m["key"], m["key_label"]) for m in markers] == [("Digit1", "1"), ("Digit2", "2")]
    s.close()


# ---- Sessions --------------------------------------------------------------
def test_new_session_keeps_the_old_one_and_inherits_the_setup(engine):
    first = engine.session_id
    cfg = engine.config()
    cfg["cameras"][2]["offset"] = -2
    engine.save_config(cfg, "Mittagsshow")
    record(engine)
    second = engine.new_session("Abendshow")
    assert engine.session_id == second and engine.timeline()[1].clips == []
    assert engine.config()["cameras"][2]["offset"] == -2
    assert engine.new_session("Abendshow") != second            # gleicher Name wird unterschieden
    assert [s["name"] for s in engine.store.sessions()] == ["Abendshow (2)", "Abendshow", "Mittagsshow"]
    engine.select_session(first)
    assert [c.input for c in engine.timeline()[1].clips] == [1, 2, 3]
    info = {s["id"]: s for s in engine.store.sessions()}[first]
    assert (info["cuts"], info["markers"], info["takes"], info["recovered"]) == (2, 1, 1, 0) and info["last"]


def test_switching_is_refused_while_recording(engine):
    other = engine.new_session("Zweite")
    first = [s["id"] for s in engine.store.sessions() if s["id"] != other][0]
    engine.start_recording()
    for action in (lambda: engine.new_session("x"), lambda: engine.select_session(first),
                   lambda: engine.delete_session(other), lambda: engine.import_session(engine.store.dump_session(first))):
        with pytest.raises(RuntimeError):
            action()
    engine.select_session(other)                                # die geöffnete noch einmal: kein Fehler
    engine.delete_session(first)                                # eine andere löschen geht
    engine.stop_recording()
    assert engine.session_id == other


def test_session_file_round_trip(engine, tmp_path):
    cfg = engine.config()
    cfg["cameras"][1]["offset"] = 1
    engine.save_config(cfg, "Original")
    record(engine)
    filename, text = engine.session_file()
    assert filename == "Original.edlelch.json"
    before = {f: engine.export(f)[1] for f in ("edl", "fcp7xml", "csv")}
    new = engine.import_session(json.loads(text))
    assert new == engine.session_id and engine.store.session(new)["name"] == "Original (2)"
    engine.rename_session(new, "Original")
    after = {f: engine.export(f)[1] for f in ("edl", "fcp7xml", "csv")}
    assert after == before
    # in einem leeren Programm auf einem anderen Rechner
    other = Engine(tmp_path / "anderer", audio=False)
    other.import_session(json.loads(text))
    assert other.export("edl")[1] == before["edl"] and other.config()["cameras"][1]["offset"] == 1
    other.shutdown()


def test_bad_session_files_are_rejected(engine):
    count = len(engine.store.sessions())
    for bad in (None, {}, {"format": "edlelch-session", "version": 99, "events": []},
                {"format": "edlelch-session", "version": 1, "events": [{"kind": "boom", "frames": 1, "rate": "25"}]}):
        with pytest.raises(ValueError):
            engine.import_session(bad)
    assert len(engine.store.sessions()) == count


def test_stop_writes_a_session_file(engine, tmp_path):
    engine.save_config(engine.config(), "Show")
    record(engine)
    data = json.loads((tmp_path / "sessions" / "Show.edlelch.json").read_text(encoding="utf-8"))
    assert [e["kind"] for e in data["events"]] == ["start", "cut", "cut", "marker", "stop"]


def test_delete_moves_the_session_to_the_bin(engine, tmp_path):
    engine.save_config(engine.config(), "Weg damit")
    record(engine)
    doomed = engine.session_id
    edl = engine.export("edl")[1]
    path = Path(engine.delete_session(doomed))                  # die geöffnete Session
    assert path.parent.name == "Papierkorb"
    rest = engine.store.sessions()                              # es gibt immer eine geöffnete Session
    assert len(rest) == 1 and rest[0]["name"] != "Weg damit" and rest[0]["id"] == engine.session_id
    assert engine.timeline()[1].clips == [] and engine.store.events(engine.session_id) == []
    engine.import_session(json.loads(path.read_text(encoding="utf-8")))
    assert engine.export("edl")[1] == edl                       # aus dem Papierkorb zurückgeholt


# ---- Absturz ---------------------------------------------------------------
def test_recovery_reports_what_was_saved_and_recording_can_continue(tmp_path):
    e = Engine(tmp_path, audio=False)
    e.on_program(1)
    e.start_recording()
    time.sleep(0.15)
    e.on_program(2)
    e.add_marker(1)
    last = e.store.events(e.session_id)[-1].frames
    e._stop.set()
    e.store.close()                                             # Absturz: kein Stopp, Herzschlag älter als der Schnitt
    e2 = Engine(tmp_path, audio=False)
    assert [r["name"] for r in e2.recovered] == [e2.store.session(e2.session_id)["name"]]
    _, tl = e2.timeline()
    assert [c.input for c in tl.clips] == [1, 2] and tl.clips[-1].rec_out == last + 1 and len(tl.markers) == 1
    assert e2.detail()["recovered"] and e2.store.sessions()[0]["recovered"] == 1
    e2.dismiss_recovered()
    assert e2.detail()["recovered"] == []
    e2.on_program(3)
    e2.start_recording()                                        # in derselben Session weiterschreiben
    time.sleep(0.15)
    e2.stop_recording()
    assert [c.input for c in e2.timeline()[1].clips] == [1, 2, 3]
    e2.shutdown()
    e3 = Engine(tmp_path, audio=False)                          # sauber beendet: kein Hinweis mehr
    assert e3.recovered == []
    e3.shutdown()


def test_kill_9_loses_nothing(tmp_path):
    """Das laufende Programm hart beenden (wie Absturz oder Stromausfall) und neu starten."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "edlelch", "--headless", "--no-audio", "--port", str(port),
                             "--data-dir", str(tmp_path)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def get(path):
        return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3).read())

    try:
        for _ in range(100):
            try:
                get("/api/state")
                break
            except OSError:
                time.sleep(0.1)
        get("/api/cut/1")
        get("/api/record/start")
        for cam in (2, 3, 4):
            time.sleep(0.2)
            get(f"/api/cut/{cam}")
        get("/api/marker/2?note=kurz%20vor%20dem%20Absturz")
        os.kill(proc.pid, signal.SIGKILL)                       # unmittelbar nach dem letzten Ereignis
        proc.wait(timeout=5)
    finally:
        if proc.poll() is None:
            proc.kill()
    e = Engine(tmp_path, audio=False)
    _, tl = e.timeline()
    assert [c.input for c in tl.clips] == [1, 2, 3, 4]
    assert [m.note for m in tl.markers] == ["kurz vor dem Absturz"]
    assert len(e.recovered) == 1 and not e.recording
    assert "001" in e.export("edl")[1]
    e.shutdown()


def test_terminate_closes_the_recording_properly(tmp_path):
    """Ein normales Beenden (SIGTERM, zum Beispiel Dienst stoppen) ist kein Absturz."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "edlelch", "--headless", "--no-audio", "--port", str(port),
                             "--data-dir", str(tmp_path)], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def get(path):
        return json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3).read())

    try:
        for _ in range(100):
            try:
                get("/api/state")
                break
            except OSError:
                time.sleep(0.1)
        get("/api/cut/1")
        get("/api/record/start")
        time.sleep(0.2)
        get("/api/cut/2")
        time.sleep(0.2)
        proc.terminate()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert not (tmp_path / "edlelch.sqlite-wal").exists()         # alles steckt in der einen Datei
    assert (tmp_path / "sessions").is_dir()                       # Session-Datei wurde geschrieben
    e = Engine(tmp_path, audio=False)
    assert e.recovered == [] and [c.input for c in e.timeline()[1].clips] == [1, 2]
    assert e.store.events(e.session_id)[-1].clock != "recovered"
    e.shutdown()


# ---- Schnittstelle ---------------------------------------------------------
def test_session_api(tmp_path):
    from edlelch.server import create_app
    engine = Engine(tmp_path, audio=False)
    client = create_app(engine).test_client()
    first = engine.session_id
    record(engine)
    assert client.put(f"/api/sessions/{first}", json={"name": "Erste"}).status_code == 200
    assert client.put(f"/api/sessions/{first}", json={"name": " "}).status_code == 400
    r = client.get(f"/api/sessions/{first}/file")
    assert "Erste.edlelch.json" in r.headers["Content-Disposition"]
    assert Path(client.post(f"/api/sessions/{first}/backup").json["path"]).exists()
    new = client.post("/api/sessions/import", json={"data": json.loads(r.get_data(as_text=True))}).json["id"]
    d = client.get("/api/detail").json
    assert d["session"] == {"id": new, "name": "Erste (2)"} and len(d["clips"]) == 3
    assert {s["name"]: (s["cuts"], s["markers"]) for s in d["sessions"]} == {"Erste": (2, 1), "Erste (2)": (2, 1)}
    assert client.post("/api/sessions/import", json={"data": {"format": "x"}}).status_code == 400
    client.post("/api/record/start")
    assert client.post(f"/api/sessions/{first}/select").status_code == 409
    assert client.delete(f"/api/sessions/{new}").status_code == 409
    client.post("/api/record/stop")
    assert Path(client.delete(f"/api/sessions/{new}").json["backup"]).exists()
    assert client.get("/api/detail").json["session"]["id"] == first
    assert client.delete("/api/sessions/999").status_code == 404
    assert isinstance(client.get("/api/serial-ports").json, list)
    assert client.post("/api/recovered/dismiss").status_code == 200
    engine.shutdown()


def test_toggle_twice_in_a_row_counts_once(engine):
    """Umschalten für Steuerungen mit nur einer Adresse: Prellen beendet die Aufnahme nicht."""
    engine.on_program(1)
    assert engine.toggle_recording() is True and engine.recording
    assert engine.toggle_recording() is False and engine.recording          # sofort noch einmal: übergangen
    time.sleep(0.55)
    assert engine.toggle_recording() is True and not engine.recording       # später: stoppt wie gewünscht
    assert [e.kind for e in engine.store.events(engine.session_id)] == ["start", "stop"]
