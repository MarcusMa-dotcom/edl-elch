#!/bin/bash
# Baut EDL-Elch.app mit allen Laufzeiten (Python, Bibliotheken, PortAudio) und packt sie als ZIP.
#   packaging/build_mac.sh
# Ergebnis: release/EDL-Elch-macOS-<Architektur>.zip
set -e
cd "$(dirname "$0")/.."
if ! .venv/bin/python -c "import edlelch, flask, waitress, webview, atemwire, tallytapir, serial" 2>/dev/null; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -e ".[window,atem,tsl,gpio]"
fi
.venv/bin/python -m pip install -q pyinstaller
rm -rf build dist
.venv/bin/python -m PyInstaller --noconfirm --distpath dist --workpath build packaging/EDL-Elch.spec
mkdir -p release
ZIP="release/EDL-Elch-macOS-$(uname -m).zip"
rm -f "$ZIP"
ditto -c -k --keepParent "dist/EDL-Elch.app" "$ZIP"
ls -lh "$ZIP"
