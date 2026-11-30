#!/bin/bash
# EDL-Elch starten. Richtet beim ersten Mal (oder nach dem Verschieben des Ordners) die Umgebung ein.
#   ./start.sh              Fenster-App
#   ./start.sh --headless   nur Web-Oberfläche (z. B. Raspberry Pi)
cd "$(dirname "$0")" || exit 1
if ! .venv/bin/python -c "import edlelch, flask, waitress, numpy, sounddevice, serial, zeroconf" 2>/dev/null; then
  echo "Richte die Python-Umgebung ein …"
  rm -rf .venv
  python3 -m venv .venv && .venv/bin/python -m pip install -q --upgrade pip \
    && .venv/bin/python -m pip install -q -e ".[window,atem,tsl,gpio]" || exit 1
fi
exec .venv/bin/python -m edlelch "$@"
