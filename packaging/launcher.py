"""Einstieg für die gebaute Mac-App (PyInstaller)."""
import os
import sys
from pathlib import Path

# Eine App ohne Terminal hat keine Standardausgabe. Meldungen gehen in eine Protokolldatei.
if sys.stdout is None or sys.stderr is None:
    log_dir = Path.home() / "Library" / "Logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / "EDL-Elch.log", "a", buffering=1, encoding="utf-8")
    sys.stdout = sys.stdout or log
    sys.stderr = sys.stderr or log

from edlelch.__main__ import main  # noqa: E402

if __name__ == "__main__":
    main()
