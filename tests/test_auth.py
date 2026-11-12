"""Web-App: Anmeldung, Rollen Admin und Redakteur, Passwort-Hashes, Schutz der Schnittstelle."""
import sqlite3
import time

import pytest

from edlelch import auth
from edlelch.engine import Engine
from edlelch.server import create_app

REMOTE = {"REMOTE_ADDR": "192.168.1.50"}       # ein anderes Gerät im Netzwerk
PW_ADMIN, PW_RED = "regie-geheim-1", "redaktion-geheim-1"


@pytest.fixture
def world(tmp_path):
    engine = Engine(tmp_path, audio=False)
    engine.set_network(enabled=True)               # Web-App für andere Geräte einschalten
    app = create_app(engine)
    engine.create_user("Regie", "admin", PW_ADMIN)
    engine.create_user("Redaktion", "redakteur", PW_RED)
    yield engine, app, tmp_path
    engine.shutdown()


def remote(app, name=None, password=None):
    """Client von einem anderen Gerät, auf Wunsch angemeldet."""
    c = app.test_client()
    c.environ_base.update(REMOTE)
    if name:
        r = c.post("/login", data={"name": name, "password": password})
        assert r.status_code == 302, r.get_data(as_text=True)
        c.landed = r.headers["Location"]
    return c


# ---- Passwörter ------------------------------------------------------------
def test_passwords_are_stored_as_salted_hashes_only(world):
    engine, _, tmp_path = world
    engine.create_user("Zweite", "redakteur", PW_RED)                 # gleiches Passwort wie „Redaktion“
    engine.store.checkpoint()
    raw = (tmp_path / "edlelch.sqlite").read_bytes()
    assert PW_ADMIN.encode() not in raw and PW_RED.encode() not in raw
    rows = dict(sqlite3.connect(tmp_path / "edlelch.sqlite").execute("SELECT name, pwhash FROM users"))
    assert all(h.startswith("pbkdf2:sha256:600000$") for h in rows.values())
    assert rows["Redaktion"] != rows["Zweite"]                        # eigenes Salz je Passwort
    assert auth.verify_password(rows["Regie"], PW_ADMIN) and not auth.verify_password(rows["Regie"], PW_RED)
    assert not auth.verify_password(None, "egal")                     # unbekannter Nutzer
    assert all("pwhash" not in u for u in engine.store.users())


def test_user_rules(world):
    engine, _, _ = world
    for name, role, pw in (("", "admin", PW_ADMIN), ("X", "chef", PW_ADMIN), ("X", "admin", "kurz"),
                           ("regie", "admin", PW_ADMIN)):             # Name gibt es schon (Groß/klein egal)
        with pytest.raises(ValueError):
            engine.create_user(name, role, pw)
    assert engine.check_login("regie", PW_ADMIN)["role"] == "admin"   # Anmeldename ohne Groß/klein
    assert engine.check_login("Regie", "falsch") is None and engine.check_login("niemand", PW_ADMIN) is None


# ---- Zugang ----------------------------------------------------------------
def test_other_devices_need_a_login(world):
    _, app, _ = world
    c = remote(app)
    assert c.get("/").headers["Location"] == "/login"
    assert c.get("/redaktion").headers["Location"] == "/login"
    assert c.get("/login").status_code == 200
    for method, path in (("get", "/api/state"), ("get", "/api/detail"), ("get", "/api/redaktion"), ("get", "/api/users"),
                         ("post", "/api/marker/1"), ("post", "/api/record/start"), ("get", "/api/export/edl"),
                         ("get", "/api/me"), ("put", "/api/config"), ("post", "/api/users")):
        assert getattr(c, method)(path).status_code == 401, path
    assert c.post("/login", data={"name": "Regie", "password": "falsch"}).headers["Location"] == "/login?fehler=falsch"
    assert c.get("/api/state").status_code == 401


def test_this_machine_is_admin_without_login(world):
    engine, app, _ = world
    c = app.test_client()
    assert c.get("/api/me").json == {"name": "", "role": "admin", "role_label": "Admin", "local": True,
                                     "version": c.get("/api/me").json["version"]}
    assert c.get("/").status_code == 200 and c.get("/api/users").status_code == 200
    assert c.get("/api/record/toggle").json == {"recording": True}    # Stream Deck am selben Rechner
    assert c.get("/api/marker/1").status_code == 200
    # angemeldet gilt auch hier die Rolle des Nutzers, zum Ausprobieren der Redaktionsansicht
    c.post("/login", data={"name": "Redaktion", "password": PW_RED})
    assert c.get("/api/me").json["role"] == "redakteur" and c.get("/api/detail").status_code == 403
    assert c.post("/logout").headers["Location"] == "/"
    assert c.get("/api/me").json["local"] is True


def test_editor_may_set_name_and_annotate_markers_and_nothing_else(world):
    engine, app, _ = world
    c = remote(app, "Redaktion", PW_RED)
    assert c.landed == "/redaktion" and c.get("/").headers["Location"] == "/redaktion"
    assert c.get("/redaktion").status_code == 200
    assert c.get("/api/me").json["role_label"] == "Redakteur"
    assert c.get("/api/state").status_code == 200
    assert c.post("/api/marker/1").status_code == 409                 # Aufnahme läuft noch nicht
    engine.on_program(1)
    engine.start_recording()
    time.sleep(0.1)
    mid = c.post("/api/marker/2", json={"note": "Applaus"}).json["id"]
    assert c.put(f"/api/events/{mid}/note", json={"note": "Applaus, sehr lang"}).status_code == 200
    assert c.put("/api/marker-labels", json={"markers": [{"label": "Top", "color": "blue"},
                                                           {"label": "Versprecher"}]}).status_code == 200
    d = c.get("/api/redaktion").json
    assert [t["label"] for t in d["types"]][:3] == ["Top", "Versprecher", "Audio-Fehler"]
    assert d["types"][0]["color"] == "blue" and d["types"][0]["key"] == "Digit1"     # Tasten bleiben
    assert [(m["label"], m["note"]) for m in d["markers"]] == [("Versprecher", "Applaus, sehr lang")]
    start_id = engine.store.events(engine.session_id)[0].id
    assert c.put(f"/api/events/{start_id}/note", json={"note": "x"}).status_code == 404   # nur an Markern
    forbidden = [("post", "/api/record/stop"), ("post", "/api/record/toggle"), ("post", "/api/cut/3"),
                 ("get", "/api/detail"), ("put", "/api/config"), ("put", "/api/settings"), ("get", "/api/devices"),
                 ("delete", f"/api/events/{mid}"), ("post", "/api/sessions"), ("post", "/api/sessions/import"),
                 ("post", f"/api/sessions/{engine.session_id}/select"), ("delete", f"/api/sessions/{engine.session_id}"),
                 ("put", f"/api/sessions/{engine.session_id}"), ("get", f"/api/sessions/{engine.session_id}/file"),
                 ("get", "/api/export/edl"), ("post", "/api/export-all"), ("get", "/api/users"), ("post", "/api/users"),
                 ("put", "/api/users/1"), ("delete", "/api/users/1"), ("get", "/api/network"), ("put", "/api/network"),
                 ("get", "/api/source/log"), ("get", "/api/serial-ports"), ("post", "/api/recovered/dismiss")]
    for method, path in forbidden:
        r = getattr(c, method)(path, json={})
        assert r.status_code == 403, (method, path, r.status_code)
    assert engine.recording and engine.program == 1                   # nichts davon hat gewirkt
    assert len(engine.store.users()) == 2 and len(engine.store.sessions()) == 1
    engine.stop_recording()


def test_admin_from_another_device_can_do_everything(world):
    engine, app, _ = world
    c = remote(app, "Regie", PW_ADMIN)
    assert c.landed == "/" and c.get("/").status_code == 200
    assert c.post("/api/cut/2").json == {"program": 2}
    assert c.post("/api/record/start").json == {"recording": True}
    assert c.get("/api/record/stop").status_code == 405               # ändernde GET nur am eigenen Rechner
    assert engine.recording
    assert c.post("/api/record/stop").json == {"recording": False}
    assert c.get("/api/detail").status_code == 200 and c.get("/api/export/edl").status_code == 200
    uid = c.post("/api/users", json={"name": "Neu", "role": "redakteur", "password": "neu-geheim-1"}).json["id"]
    assert c.post("/api/users", json={"name": "Neu", "role": "redakteur", "password": "neu-geheim-1"}).status_code == 400
    assert c.post("/api/users", json={"name": "Kurz", "role": "redakteur", "password": "1234"}).status_code == 400
    users = {u["name"]: u for u in c.get("/api/users").json}
    assert set(users) == {"Regie", "Redaktion", "Neu"} and users["Regie"]["self"] and "pwhash" not in users["Neu"]
    assert c.put(f"/api/users/{uid}", json={"role": "admin"}).status_code == 200
    assert remote(app, "Neu", "neu-geheim-1").get("/api/detail").status_code == 200
    assert c.delete(f"/api/users/{uid}").status_code == 200 and c.delete(f"/api/users/{uid}").status_code == 404
    assert c.delete(f"/api/users/{users['Regie']['id']}").status_code == 400      # nicht das eigene Konto
    assert engine.network() == {"enabled": True, "http_control": True, "listening": False, "port": 8765}
    assert c.post("/logout").headers["Location"] == "/login" and c.get("/api/detail").status_code == 401


def test_password_change_ends_other_logins(world):
    engine, app, _ = world
    tablet, laptop = remote(app, "Redaktion", PW_RED), remote(app, "Redaktion", PW_RED)
    assert tablet.put("/api/me/password", json={"current": "falsch", "new": "ganz-neu-123"}).status_code == 400
    assert tablet.put("/api/me/password", json={"current": PW_RED, "new": "kurz"}).status_code == 400
    assert tablet.put("/api/me/password", json={"current": PW_RED, "new": "ganz-neu-123"}).status_code == 200
    assert tablet.get("/api/state").status_code == 200                # dieses Gerät bleibt angemeldet
    assert laptop.get("/api/state").status_code == 401                # das andere fliegt raus
    assert remote(app).post("/login", data={"name": "Redaktion", "password": PW_RED}).headers["Location"].endswith("falsch")
    assert remote(app, "Redaktion", "ganz-neu-123").get("/api/state").status_code == 200
    admin = remote(app, "Regie", PW_ADMIN)                            # Admin setzt das Passwort neu
    uid = next(u["id"] for u in admin.get("/api/users").json if u["name"] == "Redaktion")
    assert admin.put(f"/api/users/{uid}", json={"password": "vom-admin-gesetzt"}).status_code == 200
    assert tablet.get("/api/state").status_code == 401
    engine.delete_user(uid)                                           # gelöschter Nutzer
    assert remote(app).post("/login", data={"name": "Redaktion", "password": "vom-admin-gesetzt"}).headers["Location"].endswith("falsch")


def test_a_forged_cookie_does_not_work(world):
    engine, app, _ = world
    c = remote(app, "Redaktion", PW_RED)
    cookie = c.get_cookie("edlelch").value
    assert PW_RED not in cookie and "pbkdf2" not in cookie
    other = Engine(world[2] / "anderer", audio=False)                 # anderer Schlüssel, gleicher Nutzer
    other.create_user("Redaktion", "redakteur", PW_RED)
    other.set_network(enabled=True)
    stranger = create_app(other).test_client()
    stranger.environ_base.update(REMOTE)
    stranger.set_cookie("edlelch", cookie)
    assert stranger.get("/api/state").status_code == 401
    other.shutdown()


def test_guessing_is_slowed_down(world):
    _, app, _ = world
    c = remote(app)
    for _ in range(5):
        assert c.post("/login", data={"name": "Regie", "password": "falsch"}).headers["Location"].endswith("falsch")
    assert c.post("/login", data={"name": "Regie", "password": PW_ADMIN}).headers["Location"].endswith("gesperrt")
    assert remote(app).post("/login", data={"name": "Redaktion", "password": PW_RED}).status_code == 302
    t = auth.Throttle()
    t.PAUSE = 0.05
    for _ in range(5):
        t.failed("k")
    assert t.blocked("k") > 0
    time.sleep(0.06)
    assert t.blocked("k") == 0


def test_requests_from_foreign_pages_are_refused(world):
    engine, app, _ = world
    c = app.test_client()                                             # Browser am eigenen Rechner
    evil = {"Origin": "https://boese.example"}
    assert c.post("/api/record/start", headers=evil).status_code == 403
    assert c.put("/api/config", json={"config": {}}, headers=evil).status_code == 403
    assert c.post("/login", data={"name": "Regie", "password": PW_ADMIN}, headers=evil).status_code == 403
    assert c.get("/api/record/toggle", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert not engine.recording
    assert c.post("/api/record/start", headers={"Origin": "http://localhost"}).status_code == 200
    assert c.get("/api/record/stop", headers={"Sec-Fetch-Site": "none"}).status_code == 200


# ---- Schalter und Protokoll ------------------------------------------------
def test_web_app_and_http_control_can_be_switched_off(tmp_path):
    engine = Engine(tmp_path, audio=False)
    app = create_app(engine)
    engine.create_user("Regie", "admin", PW_ADMIN)
    local, other = app.test_client(), remote(app)
    assert engine.network()["enabled"] is False and engine.network()["http_control"] is True   # Auslieferung
    for path in ("/", "/login", "/api/state"):
        assert other.get(path).status_code == 403                     # andere Geräte: aus
    assert other.post("/login", data={"name": "Regie", "password": PW_ADMIN}).status_code == 403
    assert local.get("/").status_code == 200 and local.get("/api/record/start").status_code == 200
    assert local.put("/api/network", json={"enabled": True}).json["enabled"] is True
    admin = remote(app, "Regie", PW_ADMIN)
    assert admin.get("/api/detail").status_code == 200
    # Steuerung über HTTP-Adressen abschalten: GET löst nichts mehr aus, die Oberfläche (POST) arbeitet weiter
    assert admin.put("/api/network", json={"http_control": False}).json == {
        "enabled": True, "http_control": False, "listening": False, "port": 8765, "addresses": admin.get("/api/network").json["addresses"]}
    assert local.get("/api/record/stop").status_code == 403 and local.get("/api/marker/1").status_code == 403
    assert local.get("/api/cut/3").status_code == 403 and engine.recording and engine.program is None
    assert local.post("/api/marker/1").status_code == 200 and local.post("/api/record/stop").status_code == 200
    assert local.get("/api/state").status_code == 200
    engine.shutdown()
    again = Engine(tmp_path, audio=False)                             # Schalter überstehen den Neustart
    assert again.network()["enabled"] is True and again.network()["http_control"] is False
    again.shutdown()


def test_log_records_what_happened_without_secrets(world):
    import io
    import zipfile
    engine, app, tmp_path = world
    red, anon = remote(app, "Redaktion", PW_RED), remote(app)
    anon.post("/login", data={"name": "Regie", "password": "ganz-falsches-passwort"})
    c = app.test_client()
    c.get("/api/cut/1")
    c.post("/api/record/start")
    time.sleep(0.1)
    c.get("/api/cut/2")
    c.get("/api/marker/3?note=vertraulich%20per%20Adresse")
    mid = red.post("/api/marker/1", json={"note": "streng vertrauliche Notiz"}).json["id"]
    red.put(f"/api/events/{mid}/note", json={"note": "noch vertraulicher"})
    red.post("/api/record/stop")                                      # darf er nicht
    c.post("/api/record/stop")
    c.get("/api/export/edl")
    c.post("/api/sessions", json={"name": "Zweite Show"})
    c.put("/api/users/1", json={"password": "neues-passwort-99"})
    text = "\n".join(c.get("/api/log?lines=500").json["lines"])
    for wanted in ("EDL-Elch", "startet", "Nutzer „Regie“ angelegt, Rolle Admin", "Anmeldung: „Redaktion“ (Redakteur) von 192.168.1.50",
                   "Anmeldung fehlgeschlagen: „Regie“ von 192.168.1.50", "HTTP-Aufruf GET /api/cut/2 von 127.0.0.1",
                   "Programm: Eingang 2 bei", "Aufnahme gestartet bei", "Marker 1 „Sehr gut“ bei", "Notiz an Marker",
                   "Aufnahme gestoppt bei", "Export edl der Session", "Neue Session „Zweite Show“",
                   "Passwort neu gesetzt", "Timecode: kein LTC, Rechnerzeit"):
        assert wanted in text, wanted
    for secret in (PW_ADMIN, PW_RED, "ganz-falsches-passwort", "neues-passwort-99", "vertraulich", "pbkdf2"):
        assert secret not in text, secret
    assert red.get("/api/log").status_code == 403 and red.get("/api/log/download").status_code == 403
    r = c.get("/api/log/download")
    assert r.mimetype == "application/zip" and "EDL-Elch-Protokoll-" in r.headers["Content-Disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.data))
    assert set(z.namelist()) == {"edlelch.log", "info.txt"} and "Aufnahme gestartet" in z.read("edlelch.log").decode()
    assert (tmp_path / "logs" / "edlelch.log").exists()
