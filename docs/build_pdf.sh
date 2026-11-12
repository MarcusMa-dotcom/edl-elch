#!/bin/bash
# Erzeugt docs/EDL-Elch-Handbuch.pdf aus docs/handbuch.html (braucht Google Chrome).
cd "$(dirname "$0")" || exit 1
CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
PROFILE="$(mktemp -d)"
"$CHROME" --headless=new --disable-gpu --no-first-run --user-data-dir="$PROFILE" \
  --no-pdf-header-footer --print-to-pdf="$PWD/EDL-Elch-Handbuch.pdf" "file://$PWD/handbuch.html" 2>/dev/null
rm -rf "$PROFILE"
ls -lh EDL-Elch-Handbuch.pdf
