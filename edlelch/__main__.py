"""Start:  python -m edlelch            Fenster-App (und Web-Oberfläche auf dem Port)
        python -m edlelch --headless Nur Web-Oberfläche, z. B. auf einem Raspberry Pi
"""
from __future__ import annotations

import argparse
import threading
import time
from pathlib import Path

import uvicorn

from .engine import Engine
from .server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(prog="edlelch", description="Schnitte und Marker gegen LTC protokollieren")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1",
                    help="0.0.0.0 macht die Oberfläche im Netzwerk erreichbar (ohne Anmeldung)")
    ap.add_argument("--data-dir", type=Path, default=Path.home() / "Documents" / "EDL-Elch")
    ap.add_argument("--headless", action="store_true", help="kein Fenster, nur Web-Oberfläche")
    ap.add_argument("--no-audio", action="store_true", help="Soundkarte nicht öffnen (Rechnerzeit statt LTC)")
    args = ap.parse_args()

    engine = Engine(args.data_dir, audio=not args.no_audio)
    server = uvicorn.Server(uvicorn.Config(create_app(engine), host=args.host, port=args.port, log_level="warning"))
    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{args.port}/"
    print(f"EDL-Elch läuft: {url}   Daten: {args.data_dir}", flush=True)

    window = None
    if not args.headless:
        try:
            import webview
            window = webview
        except Exception as e:
            print(f"Fenster nicht verfügbar ({e}), nur Web-Oberfläche.")
    try:
        if window is None:
            server.run()
        else:
            server.install_signal_handlers = lambda: None
            threading.Thread(target=server.run, name="web", daemon=True).start()
            while not server.started:
                time.sleep(0.05)
            window.settings["ALLOW_DOWNLOADS"] = True
            window.create_window("EDL-Elch", url, width=1320, height=860, min_size=(900, 600))
            window.start()
            server.should_exit = True
    finally:
        engine.shutdown()


if __name__ == "__main__":
    main()
