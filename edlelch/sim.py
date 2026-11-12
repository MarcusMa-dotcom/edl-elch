"""Probelauf ohne Technik: spielt LTC auf ein Audiogerät und sendet TSL-Tally wie ein Bildmischer.

Der Schnittplan entsteht aus einem Zufallsstartwert und ist damit wiederholbar. Jeder Schnitt wird
genau dann gesendet, wenn das zugehörige LTC-Bild den Wandler verlässt. Am Ende vergleicht das
Programm den Plan bildgenau mit dem, was EDL-Elch protokolliert hat.

Beispiel (EDL-Elch läuft, Audio-Eingang und TSL-Port sind dort eingestellt):

    python -m edlelch.sim --audio-out "VB-Cable" --dauer 120
"""
from __future__ import annotations

import argparse
import json
import random
import threading
import time
import urllib.error
import urllib.request

import numpy as np

from .ltc.generator import generate
from .timecode import RATES, Rate, frames_to_tc, tc_to_frames


def make_plan(rate: Rate, start: int, seconds: float, cameras: int, seed: int, mixes: bool = True,
              dves: bool = False) -> list[dict]:
    """Schnittplan: Liste aus {n, kind, input|marker, mix}. n zählt Bilder ab Start des LTC."""
    rng = random.Random(seed)
    fps = rate.base
    total = int(seconds * rate.fps)
    plan: list[dict] = []
    n = 6 * fps                     # Vorlauf: LTC verriegeln, Aufnahme starten
    end = total - 3 * fps
    current = 1
    while n < end:
        r = rng.random()
        if r < 0.15:
            step = rng.randint(5, 12)            # schnelle Schnittfolge
        elif r < 0.85:
            step = rng.randint(fps, 5 * fps)
        else:
            step = rng.randint(6 * fps, 9 * fps)
        if dves and cameras >= 3 and step >= 5 * fps and n + step < end and rng.random() < 0.35:
            # DVE mitten in einer langen Einstellung: zwei weitere Kameras werden rot
            extra = rng.sample([c for c in range(1, cameras + 1) if c != current], 2)
            plan.append({"n": n + 2 * fps, "kind": "dve", "extra": extra, "length": rng.randint(12, 40)})
        n += step
        if n >= end:
            break
        nxt = rng.choice([c for c in range(1, cameras + 1) if c != current])
        mix = 0
        if mixes and step > 2 * fps and rng.random() < 0.2:
            mix = rng.choice([6, 12, 25])        # Blende: beide Kameras so lange rot
        plan.append({"n": n, "kind": "cut", "input": nxt, "from": current, "mix": mix})
        current = nxt
        if rng.random() < 0.25:                  # Marker irgendwo in der Einstellung
            plan.append({"n": n + rng.randint(2, max(3, min(step, fps))), "kind": "marker",
                         "marker": rng.randint(1, 5)})
    plan.sort(key=lambda e: e["n"])
    for e in plan:
        e["tc"] = frames_to_tc(start + e["n"], rate)
    return plan


class Show:
    def __init__(self, args):
        self.args = args
        self.rate = RATES[args.rate]
        self.start = tc_to_frames(args.start, self.rate)
        self.sr = 48000
        self.plan = make_plan(self.rate, self.start, args.dauer, args.kameras, args.seed, not args.keine_blenden, args.dve)
        total = int(args.dauer * self.rate.fps)
        self.signal = generate(self.start, total, self.rate, self.sr, amplitude=0.4)
        self.dropout = None
        if args.aussetzer > 0:                   # LTC fällt mitten im Lauf aus
            a = int(total * 0.55)
            b = a + int(args.aussetzer * self.rate.fps)
            self.dropout = (a, b)
            self.signal[int(a * self.sr / self.rate.fps):int(b * self.sr / self.rate.fps)] = 0.0
        self._pos = 0
        self._map: tuple[int, float] | None = None   # (Abtastposition, Zeitpunkt am Wandler)
        self.listener = None                         # eigene Master-Clock am Kabelausgang
        self.done = threading.Event()
        self.log: list[str] = []

    # ---- Audio ------------------------------------------------------------
    def _callback(self, outdata, frames, tinfo, status):
        self._map = (self._pos, time.monotonic() + (tinfo.outputBufferDacTime - tinfo.currentTime))
        chunk = self.signal[self._pos:self._pos + frames]
        outdata[:len(chunk), 0] = chunk
        outdata[len(chunk):, 0] = 0
        outdata[:, 1:] = 0
        self._pos += frames
        if len(chunk) < frames:
            self.done.set()

    def now_n(self) -> float:
        """Welches Bild (ab Start, mit Nachkommaanteil) liegt gerade an?

        Mit Mithören: der Timecode, der am Ausgang des Kabels wirklich ankommt. Ohne: das Bild,
        das gerade den Wandler verlässt. Ein virtuelles Kabel hat eine wandernde Durchlaufzeit,
        deshalb ist nur der mitgehörte Wert bildgenau.
        """
        if self.listener is not None:
            f = self.listener.position()
            if f is not None:
                return f - self.start
        pos, t = self._map
        return ((time.monotonic() - t) * self.sr + pos) / self.sr * self.rate.fps

    def seconds_until(self, n: float) -> float:
        return (n - self.now_n()) / self.rate.fps

    def wait_until(self, n: float) -> None:
        while True:
            d = self.seconds_until(n)
            if d <= 0:
                return
            # grob schlafen, die letzten 15 ms in kurzen Schritten: sleep() kommt oft zu spät zurück
            time.sleep(min(d - 0.015, 0.2) if d > 0.02 else 0.0003)

    # ---- EDL-Elch fernbedienen -----------------------------------------------
    def api(self, path: str, method: str = "GET", body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.args.app.rstrip("/") + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{path}: {e.code} {e.read().decode(errors='replace')}") from None

    # ---- Ablauf -----------------------------------------------------------
    def run(self) -> dict:
        import sounddevice as sd
        from tallytapir import Display, Sender, Tally

        a = self.args
        out = next((i for i, d in enumerate(sd.query_devices())
                    if d["name"] == a.audio_out and d["max_output_channels"] > 0), None)
        if out is None:
            raise SystemExit(f"Audio-Ausgang „{a.audio_out}“ nicht gefunden")
        channels = min(2, sd.query_devices(out)["max_output_channels"])
        make = Sender.tcp if a.transport == "tcp" else Sender.udp
        sender = make(a.tsl_host, a.tsl_port, protocol=a.protocol)
        first = a.erste_adresse
        on_air: set[int] = {1}

        def display(cam: int) -> Display:
            lamp = Tally.RED if cam in on_air else Tally.OFF
            return Display(first + cam - 1, f"CAM {cam}", Tally.OFF, Tally.OFF, lamp, 3, None)

        def send(cams) -> None:
            sender.send_displays([display(c) for c in cams])

        phase = a.phase
        rng = random.Random(a.seed + 1)
        if a.aufnahme != "tc":
            # Aufnahme mit doppelter Bildrate: EDL-Elch soll auf das einzelne Bild umrechnen
            d = self.api("/api/detail")
            d["config"]["record_fps"] = a.aufnahme
            self.api("/api/config", "PUT", {"name": d["session"]["name"], "config": d["config"]})
        reader = None
        if a.mithoeren:
            from .clock import MasterClock
            from .ltc.audio import LTCReader
            self.listener = MasterClock()
            reader = LTCReader(self.listener)
            reader.forced_rate = self.rate
            reader.start(a.mithoeren, a.mithoeren_kanal)
            if not reader.status()["running"]:
                raise SystemExit(f"Mithören auf „{a.mithoeren}“ nicht möglich: {reader.status()['error']}")
        with sender, sd.OutputStream(device=out, channels=channels, samplerate=self.sr,
                                     dtype="float32", callback=self._callback, latency="low"):
            while self._map is None:
                time.sleep(0.01)
            if self.listener is not None:
                deadline = time.monotonic() + 5
                while self.listener.position() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                if self.listener.position() is None:
                    raise SystemExit("Der mitgehörte Eingang liefert keinen LTC.")
            send(range(1, a.kameras + 1))
            # warten, bis EDL-Elch den Timecode verriegelt hat
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and self.api("/api/state")["clock"] != "locked":
                time.sleep(0.1)
            state = self.api("/api/state")
            if state["clock"] != "locked":
                raise SystemExit("EDL-Elch hat den LTC nicht verriegelt. Audio-Eingang und Kanal prüfen.")
            self.log.append(f"LTC verriegelt: {state['tc']}, {state['rate_label']}")
            self.wait_until(4 * self.rate.base)
            send(range(1, a.kameras + 1))
            self.api("/api/record/start", "POST")
            t_rec = time.monotonic()
            last_refresh = time.monotonic()
            # Blenden in zwei Schritte zerlegen: neue Kamera rot, später alte Kamera aus
            actions: list[tuple[int, int, str, dict]] = []
            for i, ev in enumerate(self.plan):
                actions.append((ev["n"], i, ev["kind"], ev))
                if ev["kind"] == "cut" and ev["mix"]:
                    actions.append((ev["n"] + ev["mix"], i, "off", ev))
                if ev["kind"] == "dve":
                    actions.append((ev["n"] + ev["length"], i, "dveoff", ev))
            actions.sort(key=lambda x: (x[0], x[1]))
            for n, _i, kind, ev in actions:
                at = n + (rng.random() if phase < 0 else phase)
                if a.aufnahme != "tc":
                    # mitten ins erste oder ins zweite Bild der Timecode-Nummer
                    half = rng.randint(0, 1)
                    ev["half_off" if kind in ("off", "dveoff") else "half"] = half
                    at = n + 0.25 + 0.5 * half
                while self.seconds_until(at) > 0.6:
                    time.sleep(0.5)                       # wie ein Mischer den Zustand wiederholen
                    if time.monotonic() - last_refresh > 1.0:
                        send(range(1, a.kameras + 1))
                        last_refresh = time.monotonic()
                self.wait_until(at)
                if kind == "cut":
                    on_air.add(ev["input"])
                    if ev["mix"]:
                        send([ev["input"]])
                    else:
                        on_air.discard(ev["from"])
                        send([ev["input"], ev["from"]])   # erst neu rot, dann alt aus
                elif kind == "off":
                    if ev["from"] in on_air and ev["from"] != self._current_after(n):
                        on_air.discard(ev["from"])
                        send([ev["from"]])
                elif kind == "dve":
                    on_air.update(ev["extra"])
                    send(ev["extra"])
                elif kind == "dveoff":
                    on_air.difference_update(ev["extra"])
                    send(ev["extra"])
                else:
                    self.api(f"/api/marker/{ev['marker']}")
            self.wait_until(int(a.dauer * self.rate.fps) - self.rate.base)
            self.api("/api/record/stop", "POST")
            self.log.append(f"Aufnahme lief {time.monotonic() - t_rec:.1f} s")
            self.done.wait(timeout=3)
        if reader is not None:
            self.log.append(f"Mitgehörter Timecode: {self.listener.jumps} Sprünge der Durchlaufzeit")
            reader.stop()
        return self.compare()

    def _current_after(self, n: int) -> int:
        """Kamera, die laut Plan zum Bild n auf Sendung ist."""
        cam = 1
        for e in self.plan:
            if e["kind"] == "cut" and e["n"] <= n:
                cam = e["input"]
        return cam

    # ---- Auswertung -------------------------------------------------------
    def compare(self) -> dict:
        detail = self.api("/api/detail")
        g = int(detail["config"].get("global_offset", 0))
        cuts = [e for e in self.plan if e["kind"] == "cut"]
        marks = [e for e in self.plan if e["kind"] == "marker"]
        dves = [e for e in self.plan if e["kind"] == "dve"]
        clips = detail["clips"]
        logged = clips[1:]                   # der erste Clip beginnt mit dem Start der Aufnahme
        user_markers = [m for m in detail["markers"] if m["type"] >= 0]
        dve_markers = [m for m in detail["markers"] if m["label"] == "DVE"]

        k = 2 if self.args.aufnahme != "tc" else 1

        def at(p: dict, extra: int = 0, key: str = "half") -> int:
            """Geplante Stelle in Bildern der Aufnahme."""
            return (self.start + p["n"] + extra) * k + (p.get(key, 0) if k == 2 else 0)

        def count(values) -> dict:
            out: dict = {}
            for v in values:
                out[v] = out.get(v, 0) + 1
            return out

        result = {
            "geplante_schnitte": len(cuts), "protokollierte_schnitte": len(logged),
            "geplante_marker": len(marks), "protokollierte_marker": len(user_markers),
            "globaler_offset": g,
            "falsche_kamera": sum(1 for p, c in zip(cuts, logged) if c["input"] != p["input"]),
            "aufnahmeformat": self.args.aufnahme, "bilder_je_timecode": detail.get("format", {}).get("factor", 1),
            "abweichung_schnitte": count(c["rec_in"] - at(p) for p, c in zip(cuts, logged)),
            "abweichung_marker": count(m["frames"] - at(p) for p, m in zip(marks, user_markers)),
            "geplante_blenden": sum(1 for p in cuts if p["mix"]),
            "protokollierte_blenden": sum(1 for c in logged if c["transition"]),
            "abweichung_blendendauer": count(c["transition"] - (at(p, p["mix"], "half_off") - at(p))
                                             for p, c in zip(cuts, logged) if p["mix"]),
            "blende_wo_schnitt_geplant": sum(1 for p, c in zip(cuts, logged) if not p["mix"] and c["transition"]),
            "geplante_dve": len(dves), "protokollierte_dve": len(dve_markers),
            "abweichung_dve_beginn": count(m["frames"] - at(p) for p, m in zip(dves, dve_markers)),
            "abweichung_dve_dauer": count(m["duration"] - (at(p, p["length"], "half_off") - at(p))
                                          for p, m in zip(dves, dve_markers)),
            "ohne_verriegelten_ltc": sum(1 for c in clips if c["clock"] != "locked"),
            "session": detail["session"],
        }
        return result


def main() -> None:
    ap = argparse.ArgumentParser(prog="edlelch.sim", description="Probelauf: LTC und TSL-Mischer simulieren")
    ap.add_argument("--app", default="http://127.0.0.1:8765", help="Adresse des laufenden EDL-Elch")
    ap.add_argument("--audio-out", default="VB-Cable", help="Audio-Ausgang, der zum LTC-Eingang von EDL-Elch führt")
    ap.add_argument("--tsl-host", default="127.0.0.1")
    ap.add_argument("--tsl-port", type=int, default=9800)
    ap.add_argument("--transport", default="udp", choices=["udp", "tcp"])
    ap.add_argument("--protocol", default="v5.0", choices=["v3.1", "v4.0", "v5.0"])
    ap.add_argument("--erste-adresse", type=int, default=0, help="TSL-Adresse von Kamera 1")
    ap.add_argument("--rate", default="25", choices=sorted(RATES))
    ap.add_argument("--start", default="10:00:00:00")
    ap.add_argument("--dauer", type=float, default=120.0, help="Sekunden")
    ap.add_argument("--kameras", type=int, default=4)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--phase", type=float, default=0.5,
                    help="Lage des Schnitts im Bild (0 bis 1), negativ = zufällig")
    ap.add_argument("--aufnahme", default="tc", choices=["tc", "50", "59.94", "60"],
                    help="Aufnahmeformat mit doppelter Bildrate: Schnitte fallen abwechselnd auf das erste und "
                         "das zweite Bild einer Timecode-Nummer, verglichen wird bildgenau")
    ap.add_argument("--mithoeren", default="", metavar="GERÄT",
                    help="Audio-Eingang, an dem derselbe LTC anliegt wie bei EDL-Elch. Die Schnitte richten sich "
                         "dann nach dem dort ankommenden Timecode (nötig bei virtuellen Kabeln)")
    ap.add_argument("--mithoeren-kanal", type=int, default=0)
    ap.add_argument("--aussetzer", type=float, default=0.0, help="LTC fällt mitten im Lauf so viele Sekunden aus")
    ap.add_argument("--keine-blenden", action="store_true")
    ap.add_argument("--dve", action="store_true", help="auch DVE-Effekte einstreuen (mehr als zwei Kameras rot)")
    ap.add_argument("--plan", help="Schnittplan und Ergebnis als JSON in diese Datei schreiben")
    args = ap.parse_args()
    show = Show(args)
    print(f"Probelauf: {args.dauer:.0f} s ab {args.start}, {show.rate.label}, "
          f"{sum(1 for e in show.plan if e['kind'] == 'cut')} Schnitte, "
          f"{sum(1 for e in show.plan if e['kind'] == 'cut' and e['mix'])} davon Blenden, "
          f"{sum(1 for e in show.plan if e['kind'] == 'dve')} DVE, "
          f"{sum(1 for e in show.plan if e['kind'] == 'marker')} Marker, TSL {args.protocol} {args.transport.upper()}", flush=True)
    result = show.run()
    for line in show.log:
        print(line)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.plan:
        with open(args.plan, "w", encoding="utf-8") as f:
            json.dump({"start": args.start, "rate": args.rate, "dropout": show.dropout,
                       "plan": show.plan, "ergebnis": result}, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
