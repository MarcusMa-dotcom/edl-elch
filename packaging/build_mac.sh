#!/bin/bash
# Baut EDL-Elch.app mit allen Laufzeiten (Python, Bibliotheken, PortAudio) und packt sie als DMG und ZIP.
#   packaging/build_mac.sh
# Ergebnis: release/EDL-Elch-macOS-<Architektur>.dmg und .zip
#
# Signieren und Beglaubigen (optional, braucht eine Mitgliedschaft im Apple Developer Program):
#   CODESIGN_IDENTITY="Developer ID Application: Firma GmbH (TEAMID)"  signiert App und DMG
#   NOTARY_PROFILE="edlelch"   Name eines mit `xcrun notarytool store-credentials` gespeicherten Zugangs;
#                              reicht die DMG bei Apple ein und heftet die Bestätigung an
# Ohne diese Variablen entsteht wie bisher eine nur lokal signierte App.
set -e
cd "$(dirname "$0")/.."
if ! .venv/bin/python -c "import edlelch, flask, waitress, webview, atemwire, tallytapir, serial, zeroconf" 2>/dev/null; then
  python3 -m venv .venv
  .venv/bin/python -m pip install -q --upgrade pip
  .venv/bin/python -m pip install -q -e ".[window,atem,tsl,gpio]"
fi
.venv/bin/python -m pip install -q pyinstaller
rm -rf build dist
.venv/bin/python -m PyInstaller --noconfirm --distpath dist --workpath build packaging/EDL-Elch.spec
APP="dist/EDL-Elch.app"
if [ -n "$CODESIGN_IDENTITY" ]; then
  echo "Signiere mit: $CODESIGN_IDENTITY"
  codesign --force --deep --timestamp --options runtime --entitlements packaging/entitlements.plist \
    --sign "$CODESIGN_IDENTITY" "$APP"
  codesign --verify --deep --strict "$APP"
fi
mkdir -p release
ARCH="$(uname -m)"
ZIP="release/EDL-Elch-macOS-$ARCH.zip"
DMG="release/EDL-Elch-macOS-$ARCH.dmg"
rm -f "$ZIP" "$DMG"
ditto -c -k --keepParent "$APP" "$ZIP"
# DMG: die App und eine Verknüpfung auf „Programme“ zum Hinüberziehen
STAGE="$(mktemp -d)"
ditto "$APP" "$STAGE/EDL-Elch.app"
ln -s /Applications "$STAGE/Programme"
hdiutil create -quiet -volname "EDL-Elch" -srcfolder "$STAGE" -fs HFS+ -format UDZO -ov "$DMG"
rm -rf "$STAGE"
if [ -n "$CODESIGN_IDENTITY" ]; then
  codesign --force --timestamp --sign "$CODESIGN_IDENTITY" "$DMG"
  if [ -n "$NOTARY_PROFILE" ]; then
    xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait
    xcrun stapler staple "$DMG"
  fi
fi
hdiutil verify -quiet "$DMG"
ls -lh "$DMG" "$ZIP"
