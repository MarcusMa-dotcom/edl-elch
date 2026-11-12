"""Start:  python -m edlelch            Fenster-App (und Web-App auf dem Port)
        python -m edlelch --headless Nur Web-App, z. B. auf einem Raspberry Pi
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
from pathlib import Path

from waitress.server import create_server

from .engine import Engine
from .server import create_app, lan_addresses


def main() -> None:
    ap = argparse.ArgumentParser(prog="edlelch", description="Schnitte und Marker gegen LTC protokollieren")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default=None,
                    help="127.0.0.1: nur dieser Rechner. 0.0.0.0: auch aus dem Netzwerk, dort nur mit Anmeldung. "
                         "Ohne Angabe gilt die Einstellung „Zugriff aus dem Netzwerk“ der App.")
    ap.add_argument("--data-dir", type=Path, default=Path.home() / "Documents" / "EDL-Elch")
    ap.add_argument("--headless", action="store_true", help="kein Fenster, nur Web-App")
    ap.add_argument("--no-audio", action="store_true", help="Soundkarte nicht öffnen (Rechnerzeit statt LTC)")
    args = ap.parse_args()

    engine = Engine(args.data_dir, audio=not args.no_audio)
    host = args.host or ("0.0.0.0" if engine.network()["enabled"] else "127.0.0.1")
    engine.web = {"host": host, "port": args.port}
    try:
        server = create_server(create_app(engine), host=host, port=args.port, threads=16, ident="EDL-Elch")
    except OSError as e:
        engine.shutdown()
        raise SystemExit(f"Port {args.port} lässt sich nicht öffnen: {e}. Läuft EDL-Elch schon? Sonst --port wählen.")
    url = f"http://127.0.0.1:{args.port}/"
    print(f"EDL-Elch läuft: {url}   Daten: {args.data_dir}", flush=True)
    if host not in ("127.0.0.1", "localhost", "::1"):
        for address in lan_addresses():
            print(f"Im Netzwerk mit Anmeldung: http://{address}:{args.port}/", flush=True)

    def terminate(*_):
        # "kill" oder das Stoppen eines Dienstes: laufende Aufnahme abschließen, dann erst enden
        engine.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, terminate)

    window = None
    if not args.headless:
        try:
            import webview
            window = webview
        except Exception as e:
            print(f"Fenster nicht verfügbar ({e}), nur Web-App.")
    try:
        if window is None:
            server.run()
        else:
            threading.Thread(target=server.run, name="web", daemon=True).start()
            window.settings["ALLOW_DOWNLOADS"] = True
            win = window.create_window("EDL-Elch", url, width=1320, height=860, min_size=(900, 600))
            # Beim Beenden über das Menü kehrt start() auf dem Mac nicht zurück. Deshalb schon beim
            # Schließen des Fensters die Aufnahme abschließen und die Datenbank zurückschreiben.
            win.events.closing += lambda: engine.shutdown()
            window.start()
    except KeyboardInterrupt:
        pass
    finally:
        engine.shutdown()


if __name__ == "__main__":
    main()
