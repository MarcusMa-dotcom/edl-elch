"""Web-Oberfläche und Schnittstelle (FastAPI). Das Fenster der App zeigt dieselbe Seite."""
from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response

from .engine import Engine

WEB = Path(__file__).parent / "web"


def create_app(engine: Engine) -> FastAPI:
    app = FastAPI(title="EDL-Elch", docs_url=None, redoc_url=None)

    @app.exception_handler(RuntimeError)
    async def runtime_error(_request, exc: RuntimeError):
        return JSONResponse({"error": str(exc)}, status_code=409)

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/state")
    def state():
        return engine.state()

    @app.get("/api/detail")
    def detail():
        return engine.detail()

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        try:
            while True:
                await socket.send_json(engine.state())
                await asyncio.sleep(0.1)
        except (WebSocketDisconnect, RuntimeError):
            pass

    # ---- Bedienung: auch per GET, damit ein Stream Deck die Adresse aufrufen kann ----
    @app.api_route("/api/record/{action}", methods=["GET", "POST"])
    def record(action: str):
        if action == "toggle":
            action = "stop" if engine.recording else "start"
        if action == "start":
            engine.start_recording()
        elif action == "stop":
            engine.stop_recording()
        else:
            raise HTTPException(404)
        return {"recording": engine.recording}

    @app.api_route("/api/marker/{number}", methods=["GET", "POST"])
    def marker(number: int, note: str = ""):
        try:
            return engine.add_marker(number - 1, note)
        except ValueError as e:
            raise HTTPException(404, str(e))

    @app.api_route("/api/cut/{input_id}", methods=["GET", "POST"])
    def cut(input_id: int, request: Request):
        engine.on_program(input_id, origin=f"HTTP von {request.client.host if request.client else '?'}")
        return {"program": engine.program}

    @app.get("/api/source/log")
    def source_log():
        """Fehlersuche: was die Quelle zuletzt empfangen hat und welche Wechsel daraus wurden."""
        return {"received": list(engine.source.trace) if engine.source else [],
                "program": list(engine.program_log)}

    @app.delete("/api/events/{event_id}")
    def delete_event(event_id: int):
        engine.delete_event(event_id)
        return {"ok": True}

    @app.put("/api/events/{event_id}/note")
    def set_note(event_id: int, body: dict = Body(...)):
        engine.set_note(event_id, str(body.get("note", "")))
        return {"ok": True}

    # ---- Einrichtung ----
    @app.get("/api/devices")
    def devices():
        return engine.reader.devices()

    @app.put("/api/settings")
    def settings(body: dict = Body(...)):
        if engine.recording:
            raise RuntimeError("Während der Aufnahme lassen sich Eingang und Quelle nicht ändern")
        return engine.save_settings(body)

    @app.put("/api/config")
    def config(body: dict = Body(...)):
        engine.save_config(body.get("config", {}), body.get("name"))
        return {"ok": True}

    @app.post("/api/sessions")
    def new_session(body: dict = Body(...)):
        return {"id": engine.new_session(str(body.get("name", "")))}

    @app.post("/api/sessions/{session_id}/select")
    def select_session(session_id: int):
        try:
            engine.select_session(session_id)
        except KeyError:
            raise HTTPException(404)
        return {"ok": True}

    # ---- Export ----
    @app.get("/api/export/{fmt}")
    def export_file(fmt: str, session: int | None = None):
        try:
            filename, text = engine.export(fmt, session)
        except KeyError:
            raise HTTPException(404)
        return Response(text.encode("utf-8"), media_type="application/octet-stream", headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})

    @app.post("/api/export-all")
    def export_all():
        return {"files": engine.export_all()}

    return app
