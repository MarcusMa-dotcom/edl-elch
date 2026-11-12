#!/bin/bash
# Probelauf ohne Technik: startet ein frisches EDL-Elch (LTC über das virtuelle Kabel "VB-Cable",
# Quelle TSL auf Port 9811), simuliert LTC und Mischer und vergleicht Protokoll und Schnittplan.
#
#   probelauf/probelauf.sh <Name> <udp|tcp[:v3.1|v4.0|v5.0]> <auto|25|29.97df|...> [Argumente für edlelch.sim]
#   probelauf/probelauf.sh laufA udp auto --dauer 180 --aussetzer 3 --seed 1 --mithoeren VB-Cable
#   probelauf/probelauf.sh laufB tcp:v3.1 auto --dauer 75 --seed 7 --rate 29.97df --start "10:00:40;00" --protocol v3.1 --mithoeren VB-Cable
#
# Ergebnisse (Datenbank, Schnittplan, Empfangsprotokoll) liegen danach in probelauf/laeufe/<Name>.
PRJ="$(cd "$(dirname "$0")/.." && pwd)"; SP="$PRJ/probelauf/laeufe"; mkdir -p "$SP"
NAME="$1"; TR="$2"; RATE="$3"; shift 3
cd "$PRJ" || exit 1
pkill -f "edlelch --headless --port 8770" 2>/dev/null; sleep 1
rm -rf "$SP/$NAME"; mkdir -p "$SP/$NAME"
.venv/bin/python - "$SP/$NAME" "$TR" "$RATE" <<'PY'
import sys
from pathlib import Path
from edlelch.store import Store
s = Store(Path(sys.argv[1]) / "edlelch.sqlite")
s.save_settings({"audio": {"device": "VB-Cable", "channel": 0}, "rate": sys.argv[3],
                 "source": {"type": "tsl", "tsl_transport": sys.argv[2].split(":")[0], "tsl_protocol": (sys.argv[2].split(":") + ["auto"])[1],
                            "tsl_port": 9811, "tsl_first_address": 0}})
s.close()
PY
(.venv/bin/python -m edlelch --headless --port 8770 --data-dir "$SP/$NAME" > "$SP/$NAME/app.log" 2>&1 &)
sleep 3
.venv/bin/python - "$NAME" <<'PY'
import json, sys, urllib.request
def api(path, method="GET", body=None):
    req = urllib.request.Request("http://127.0.0.1:8770"+path, data=json.dumps(body).encode() if body is not None else None, method=method, headers={"Content-Type":"application/json"})
    return json.loads(urllib.request.urlopen(req).read())
cfg = api("/api/detail")["config"]
cfg["cameras"] = cfg["cameras"][:4]
for cam, off in zip(cfg["cameras"], (0, -1, -2, 1)):
    cam["offset"] = off; cam["clip"] = f"CAM{cam['input']}_ISO.mov"
api("/api/config", "PUT", {"name": sys.argv[1], "config": cfg})
PY
.venv/bin/python -m edlelch.sim --app http://127.0.0.1:8770 --tsl-port 9811 --transport "${TR%%:*}" --plan "$SP/$NAME/plan.json" "$@" > "$SP/$NAME/sim.log" 2>&1
.venv/bin/python - "$SP/$NAME/plan.json" <<'PY'
import json, sys, urllib.request
get = lambda p: json.loads(urllib.request.urlopen("http://127.0.0.1:8770" + p).read())
p = json.load(open(sys.argv[1])); r = p["ergebnis"]
from edlelch.timecode import RATES, tc_to_frames
rate = RATES[p["rate"]]; start = tc_to_frames(p["start"], rate)
d = get("/api/detail"); st = get("/api/state"); log = get("/api/source/log")
k = d.get("format", {}).get("factor", 1)          # Bilder der Aufnahme je Timecode-Nummer
print({k: v for k, v in r.items() if k != "session"})
print("LTC:", {k: st["ltc"][k] for k in ("rate", "dropped", "jumps")}, "| Uhrzustände der Clips:", sorted({c["clock"] for c in d["clips"]}))
cuts = [e for e in p["plan"] if e["kind"] == "cut"]
print("Hinweise:", [(m["tc"], m["label"], m["duration"]) for m in d["markers"] if m["type"] < 0])
unmatched = []
for c in d["clips"][1:]:
    best = min(cuts, key=lambda e: abs(start + e["n"] - c["rec_in"] // k))
    if best["input"] != c["input"] or abs(c["rec_in"] // k - start - best["n"]) > 3:
        unmatched.append((c["rec_in_tc"], c["input"], c["clock"]))
print("Schnitte ohne Gegenstück im Plan:", unmatched)
if unmatched:
    for e in log["program"]:
        if any(e["tc"] == u[0] for u in unmatched): print("   Herkunft:", e)
json.dump(log, open(sys.argv[1].replace("plan.json", "sourcelog.json"), "w"), ensure_ascii=False, indent=1)
PY
