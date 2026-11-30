"""Web-App (Flask): Oberfläche, Schnittstelle, Anmeldung und Rollen.

Wer darf was
  Admin      alles: Aufnahme, Einrichtung, Sessions, Export, Nutzer
  Redakteur  Marker setzen, Marker benennen, Notizen an Markern schreiben

Zugriff
  Vom eigenen Rechner (127.0.0.1) gilt ohne Anmeldung die Rolle Admin. So arbeiten das Fenster
  der App und ein Stream Deck am selben Rechner. Wer sich dort anmeldet, bekommt seine Rolle.
  Von anderen Geräten geht nichts ohne Anmeldung.

Schalter (Einstellungen)
  Web-App für andere Geräte: aus heißt, jede Anfrage von einem anderen Gerät wird abgewiesen.
  Steuerung über HTTP-Adressen: aus heißt, die GET-Adressen für Stream Deck und andere
  Steuerungen lösen nichts mehr aus. Die Oberfläche selbst arbeitet weiter.

Schutz vor fremden Webseiten
  Ändernde Anfragen (POST, PUT, DELETE) werden abgelehnt, wenn sie von einer anderen Webseite
  stammen. Die Adressen für das Stream Deck (GET, die etwas auslösen) gelten nur am eigenen
  Rechner und nicht, wenn ein Browser sie im Auftrag einer fremden Seite aufruft.
"""
from __future__ import annotations

import hmac
import socket
import time
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import quote, urlsplit

from flask import Flask, Response, g, jsonify, redirect, request, send_file, session
from werkzeug.exceptions import HTTPException

from . import __version__, auth
from . import log as logfile
from .engine import Engine
from .log import log
from .sources import list_serial_ports

WEB = Path(__file__).parent / "web"
LOOPBACK = {"127.0.0.1", "::1", "::ffff:127.0.0.1"}
CONTROL = ("/api/record/", "/api/marker/", "/api/cut/")     # lösen auch per GET etwas aus


def lan_addresses() -> list[str]:
    """Adressen dieses Rechners im Netzwerk (ohne etwas zu senden)."""
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    return [a for a in dict.fromkeys(found) if not a.startswith("127.")]


def create_app(engine: Engine) -> Flask:
    app = Flask("edlelch", static_folder=None)
    app.secret_key = engine.store.secret_key()
    app.config.update(SESSION_COOKIE_NAME="edlelch", SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", PERMANENT_SESSION_LIFETIME=timedelta(days=7),
                      MAX_CONTENT_LENGTH=64 * 1024 * 1024)
    app.json.ensure_ascii = False
    throttle = auth.Throttle()

    def stamp(row: dict) -> str:
        """Kennung der Anmeldung. Sie hängt am Passwort-Hash: Nach einem Passwortwechsel gelten alte
        Anmeldungen nicht mehr. Aus dem Cookie lässt sich der Hash damit nicht zurückrechnen."""
        return hmac.new(app.secret_key.encode(), row["pwhash"].encode(), "sha256").hexdigest()[:32]

    # ---- Wer fragt? --------------------------------------------------------
    def who() -> dict | None:
        if "who" in g:
            return g.who
        user = None
        uid = session.get("uid")
        if uid is not None:
            row = engine.store.user(uid)
            if row and hmac.compare_digest(str(session.get("v", "")), stamp(row)):
                user = {"id": row["id"], "name": row["name"], "role": row["role"], "local": False}
            else:
                session.clear()
        if user is None and request.remote_addr in LOOPBACK:
            user = {"id": None, "name": "", "role": "admin", "local": True}
        g.who = user
        return user

    def sign_in(row: dict) -> None:
        session.clear()
        session["uid"] = row["id"]
        session["v"] = stamp(row)
        session.permanent = True
        g.pop("who", None)

    def need(role: str):
        def deco(fn):
            @wraps(fn)
            def inner(*args, **kwargs):
                user = who()
                api = request.path.startswith("/api/")
                if user is None:
                    return (jsonify(error="Bitte anmelden"), 401) if api else redirect("/login")
                if role == "admin" and user["role"] != "admin":
                    return (jsonify(error="Dafür fehlt die Berechtigung. Das darf nur ein Admin."), 403) if api \
                        else redirect("/redaktion")
                return fn(*args, **kwargs)
            return inner
        return deco

    def body() -> dict:
        data = request.get_json(silent=True)
        return data if isinstance(data, dict) else {}

    def refuse(text: str, code: int):
        log.warning("Abgewiesen (%s): %s %s von %s: %s", code, request.method, request.path, request.remote_addr, text)
        return jsonify(error=text), code

    @app.before_request
    def guard():
        access = engine.network()
        local = request.remote_addr in LOOPBACK
        if not local and not access["enabled"]:
            return refuse("Der Zugriff von anderen Geräten ist in EDL-Elch abgeschaltet", 403)
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.host:
                return refuse("Anfrage von einer fremden Seite abgelehnt", 403)
        elif request.path.startswith(CONTROL):
            if not access["http_control"]:
                return refuse("Die Steuerung über HTTP-Adressen ist in EDL-Elch abgeschaltet", 403)
            if not local:
                return refuse("Von anderen Geräten nur per POST nach der Anmeldung", 405)
            if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
                return refuse("Anfrage von einer fremden Seite abgelehnt", 403)
            log.info("HTTP-Aufruf GET %s von %s", request.path, request.remote_addr)     # ohne den Text einer Notiz
        return None

    @app.after_request
    def no_cache(resp):
        if request.path.startswith("/api/") or resp.mimetype == "text/html":
            resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        return resp

    @app.errorhandler(RuntimeError)
    def runtime_error(exc):
        return jsonify(error=str(exc)), 409

    @app.errorhandler(ValueError)
    def value_error(exc):
        return jsonify(error=str(exc)), 400

    @app.errorhandler(KeyError)
    def key_error(_exc):
        return jsonify(error="Nicht gefunden"), 404

    @app.errorhandler(Exception)
    def unexpected(exc):
        if isinstance(exc, HTTPException):
            return exc
        log.exception("Unerwarteter Fehler bei %s %s", request.method, request.path)
        return jsonify(error=f"Unerwarteter Fehler: {exc}. Einzelheiten stehen im Protokoll."), 500

    def download(filename: str, text: str) -> Response:
        return Response(text.encode("utf-8"), mimetype="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})

    # ---- Seiten und Anmeldung ----------------------------------------------
    @app.get("/")
    def index():
        user = who()
        if user is None:
            return redirect("/login")
        if user["role"] != "admin":
            return redirect("/redaktion")
        return send_file(WEB / "index.html")

    @app.get("/redaktion")
    @need("redakteur")
    def redaktion():
        return send_file(WEB / "redaktion.html")

    @app.get("/login")
    def login_page():
        return send_file(WEB / "login.html")

    @app.post("/login")
    def login():
        name = request.form.get("name", "")
        key = f"{request.remote_addr}|{name.strip().lower()}"
        if throttle.blocked(key):
            log.warning("Anmeldung gesperrt nach zu vielen Fehlversuchen: „%s“ von %s", name.strip()[:40], request.remote_addr)
            return redirect("/login?fehler=gesperrt")
        row = engine.check_login(name, request.form.get("password", ""))
        if row is None:
            throttle.failed(key)
            log.warning("Anmeldung fehlgeschlagen: „%s“ von %s", name.strip()[:40], request.remote_addr)
            return redirect("/login?fehler=falsch")
        throttle.succeeded(key)
        sign_in(row)
        log.info("Anmeldung: „%s“ (%s) von %s", row["name"], auth.ROLES[row["role"]], request.remote_addr)
        return redirect("/" if row["role"] == "admin" else "/redaktion")

    @app.post("/logout")
    def logout():
        user = who()
        if user and not user["local"]:
            log.info("Abmeldung: „%s“ von %s", user["name"], request.remote_addr)
        session.clear()
        return redirect("/" if request.remote_addr in LOOPBACK else "/login")

    @app.get("/api/me")
    @need("redakteur")
    def me():
        user = who()
        return {"name": user["name"], "role": user["role"], "role_label": auth.ROLES[user["role"]],
                "local": user["local"], "version": __version__}

    @app.put("/api/me/password")
    @need("redakteur")
    def my_password():
        user = who()
        if user["local"]:
            raise ValueError("Ohne Anmeldung gibt es kein eigenes Passwort")
        row = engine.store.user(user["id"])
        if not auth.verify_password(row["pwhash"], body().get("current", "")):
            raise ValueError("Das bisherige Passwort stimmt nicht")
        engine.update_user(user["id"], password=str(body().get("new", "")))
        sign_in(engine.store.user(user["id"]))          # diese Anmeldung bleibt, alle anderen enden
        log.info("„%s“ hat das eigene Passwort geändert", user["name"])
        return {"ok": True}

    # ---- Anzeige -----------------------------------------------------------
    @app.get("/api/state")
    @need("redakteur")
    def state():
        return engine.state()

    @app.get("/api/redaktion")
    @need("redakteur")
    def editorial():
        return engine.editorial()

    @app.get("/api/detail")
    @need("admin")
    def detail():
        return engine.detail()

    # ---- Bedienung: am eigenen Rechner auch per GET, damit ein Stream Deck die Adresse aufrufen kann ----
    @app.route("/api/record/<action>", methods=["GET", "POST"])
    @need("admin")
    def record(action: str):
        if action == "toggle":
            switched = engine.toggle_recording()      # ein zweiter Aufruf innerhalb einer halben Sekunde zählt nicht
            return {"recording": engine.recording, "switched": switched}
        if action == "start":
            engine.start_recording()
        elif action == "stop":
            engine.stop_recording()
        else:
            return jsonify(error="Nicht gefunden"), 404
        return {"recording": engine.recording}

    @app.route("/api/marker/<int:number>", methods=["GET", "POST"])
    @need("redakteur")
    def marker(number: int):
        note = request.args.get("note", "") or str(body().get("note", ""))
        try:
            return engine.add_marker(number - 1, note[:2000])
        except ValueError as e:
            return jsonify(error=str(e)), 404

    @app.route("/api/cut/<int:input_id>", methods=["GET", "POST"])
    @need("admin")
    def cut(input_id: int):
        user = who()
        engine.on_program(input_id, origin=f"von Hand ({user['name'] or 'lokal'}, {request.remote_addr})")
        return {"program": engine.program}

    @app.get("/api/source/log")
    @need("admin")
    def source_log():
        """Fehlersuche: was die Quelle zuletzt empfangen hat und welche Wechsel daraus wurden."""
        return {"received": list(engine.source.trace) if engine.source else [],
                "program": list(engine.program_log)}

    @app.delete("/api/events/<int:event_id>")
    @need("admin")
    def delete_event(event_id: int):
        engine.delete_event(event_id)
        return {"ok": True}

    @app.put("/api/events/<int:event_id>/note")
    @need("redakteur")
    def set_note(event_id: int):
        engine.set_note(event_id, str(body().get("note", "")))      # nur Marker, sonst 404
        return {"ok": True}

    @app.put("/api/marker-labels")
    @need("redakteur")
    def marker_labels():
        engine.set_marker_labels(body().get("markers") or [])
        return {"ok": True}

    # ---- Einrichtung -------------------------------------------------------
    @app.get("/api/devices")
    @need("admin")
    def devices():
        return jsonify(engine.reader.devices())

    @app.get("/api/serial-ports")
    @need("admin")
    def serial_ports():
        return jsonify(list_serial_ports())

    @app.put("/api/settings")
    @need("admin")
    def settings():
        if engine.recording:
            raise RuntimeError("Während der Aufnahme lassen sich Eingang und Quelle nicht ändern")
        return engine.save_settings(body())

    @app.put("/api/config")
    @need("admin")
    def config():
        engine.save_config(body().get("config", {}), body().get("name"))
        return {"ok": True}

    # ---- Sessions ----------------------------------------------------------
    @app.post("/api/sessions")
    @need("admin")
    def new_session():
        return {"id": engine.new_session(str(body().get("name", "")))}

    @app.post("/api/sessions/import")
    @need("admin")
    def import_session():
        """Session-Datei laden. Legt immer eine neue Session an, bestehende bleiben unberührt."""
        return {"id": engine.import_session(body().get("data"), bool(body().get("open", True)))}

    @app.post("/api/sessions/<int:session_id>/select")
    @need("admin")
    def select_session(session_id: int):
        engine.select_session(session_id)
        return {"ok": True}

    @app.put("/api/sessions/<int:session_id>")
    @need("admin")
    def rename_session(session_id: int):
        engine.rename_session(session_id, str(body().get("name", "")))
        return {"ok": True}

    @app.delete("/api/sessions/<int:session_id>")
    @need("admin")
    def delete_session(session_id: int):
        return {"backup": engine.delete_session(session_id)}

    @app.get("/api/sessions/<int:session_id>/file")
    @need("admin")
    def session_file(session_id: int):
        return download(*engine.session_file(session_id))

    @app.post("/api/sessions/<int:session_id>/backup")
    @need("admin")
    def backup_session(session_id: int):
        return {"path": engine.backup_session(session_id)}

    @app.post("/api/jumps/dismiss")
    @need("admin")
    def dismiss_jumps():
        engine.dismiss_jumps()
        return {"ok": True}

    @app.get("/api/atem/scan")
    @need("admin")
    def atem_scan():
        """ATEM-Bildmischer im Netzwerk über Bonjour suchen (dauert etwa drei Sekunden)."""
        from .discover import find_atems
        return {"devices": find_atems()}

    @app.post("/api/recovered/dismiss")
    @need("admin")
    def dismiss_recovered():
        engine.dismiss_recovered()
        return {"ok": True}

    # ---- Export ------------------------------------------------------------
    @app.get("/api/export/<fmt>")
    @need("admin")
    def export_file(fmt: str):
        return download(*engine.export(fmt, request.args.get("session", type=int),
                                       request.args.get("multicam", "") in ("1", "true"),
                                       request.args.get("segment", type=int),
                                       request.args.get("from"), request.args.get("to")))

    @app.post("/api/export-all")
    @need("admin")
    def export_all():
        b = body()
        segment = b.get("segment")
        return {"files": engine.export_all(multicam=bool(b.get("multicam")),
                                           segment=int(segment) if segment not in (None, "") else None,
                                           tc_from=b.get("from"), tc_to=b.get("to"))}

    # ---- Einstellungen: Nutzer und Netzwerk --------------------------------
    @app.get("/api/users")
    @need("admin")
    def users():
        me_id = who()["id"]
        return jsonify([{**u, "role_label": auth.ROLES.get(u["role"], u["role"]), "self": u["id"] == me_id}
                        for u in engine.store.users()])

    @app.post("/api/users")
    @need("admin")
    def add_user():
        b = body()
        return {"id": engine.create_user(b.get("name", ""), b.get("role", ""), b.get("password", ""))}

    @app.put("/api/users/<int:user_id>")
    @need("admin")
    def update_user(user_id: int):
        b = body()
        engine.update_user(user_id, name=b.get("name"), role=b.get("role"), password=b.get("password") or None)
        if user_id == who()["id"]:                       # eigenes Konto geändert: angemeldet bleiben
            sign_in(engine.store.user(user_id))
        return {"ok": True}

    @app.delete("/api/users/<int:user_id>")
    @need("admin")
    def delete_user(user_id: int):
        if user_id == who()["id"]:
            raise ValueError("Das eigene Konto lässt sich nicht löschen, solange man damit angemeldet ist")
        engine.delete_user(user_id)
        return {"ok": True}

    @app.get("/api/network")
    @need("admin")
    def network():
        return {**engine.network(), "addresses": lan_addresses()}

    @app.put("/api/network")
    @need("admin")
    def set_network():
        b = body()
        return {**engine.set_network(b.get("enabled"), b.get("http_control")), "addresses": lan_addresses()}

    # ---- Protokoll ---------------------------------------------------------
    @app.get("/api/log")
    @need("admin")
    def log_tail():
        lines = min(2000, max(1, request.args.get("lines", 200, type=int)))
        return {"lines": logfile.tail(engine.log_dir, lines), "dir": str(engine.log_dir),
                "files": [{"name": p.name, "size": p.stat().st_size} for p in logfile.files(engine.log_dir)]}

    @app.get("/api/log/download")
    @need("admin")
    def log_download():
        user = who()
        log.info("Protokoll heruntergeladen von %s (%s)", user["name"] or "lokal", request.remote_addr)
        data = logfile.bundle(engine.log_dir, __version__, f"Datenordner {engine.data_dir}")
        name = time.strftime("EDL-Elch-Protokoll-%Y%m%d-%H%M.zip")
        return Response(data, mimetype="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    return app
