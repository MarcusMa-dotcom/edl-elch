"""Aus dem Ereignisprotokoll die Schnittfolge bilden und Offsets anwenden.

Die Ereignisse bleiben unverändert gespeichert. Der globale Offset und die
Offsets je Kamera werden erst hier eingerechnet, lassen sich also auch nach
der Aufnahme noch korrigieren.

  Record-TC  = geloggter LTC + globaler Offset   (wann der Schnitt im Programm lag)
  Source-TC  = Record-TC + Offset der Kamera     (welches Bild der ISO-Aufnahme das war)

Blenden: Sind zwei Kameras gleichzeitig rot, ist das eine weiche Blende. Der Clip der
neuen Kamera beginnt dort, wo sie rot wird, und trägt die Dauer der Blende
(transition). Die alte Kamera endet an derselben Stelle und läuft im Schnittprogramm
als Blendfleisch weiter. Mehr als zwei rote Kameras sind ein DVE-Effekt, der sich nicht
abbilden lässt: Es bleibt beim letzten Stand, dazu kommt ein Hinweis-Marker.
"""
from __future__ import annotations

from dataclasses import dataclass

from .store import Event
from .timecode import DEFAULT_RATE, RATES, Rate, frames_to_tc


@dataclass
class Clip:
    index: int
    input: int
    name: str
    reel: str
    clip: str
    offset: int
    rec_in: int
    rec_out: int
    src_in: int
    src_out: int
    duration: int
    open: bool = False       # läuft noch (Aufnahme aktiv)
    clock: str = "locked"    # Zustand der Uhr beim Einstieg
    event_id: int = 0
    transition: int = 0      # Blende am Clip-Anfang in Frames, 0 = harter Schnitt


@dataclass
class Marker:
    index: int
    event_id: int
    frames: int
    type: int                # 0-4: Marker der Redaktion, -1: Hinweis des Programms
    label: str
    color: str
    note: str
    clock: str
    duration: int = 1


@dataclass
class Timeline:
    rate: Rate
    clips: list[Clip]
    markers: list[Marker]

    def tc(self, frames: int) -> str:
        return frames_to_tc(frames, self.rate)

    def incoming(self, i: int) -> int:
        """Dauer der Blende, mit der Clip i beginnt (0 = Schnitt)."""
        return self.clips[i].transition

    def outgoing(self, i: int) -> int:
        """Dauer der Blende, mit der Clip i endet (0 = Schnitt)."""
        return self.clips[i + 1].transition if i + 1 < len(self.clips) else 0


def camera_for(config: dict, input_id: int) -> dict:
    for cam in config.get("cameras", []):
        if int(cam.get("input", -1)) == int(input_id):
            return cam
    return {"input": input_id, "name": f"Eingang {input_id}", "reel": f"IN{input_id}", "clip": "", "offset": 0}


def build_timeline(events: list[Event], config: dict, now_frames: int | None = None) -> Timeline:
    rate = DEFAULT_RATE
    for ev in events:
        rate = RATES.get(ev.rate, DEFAULT_RATE)
        break
    day = rate.day_frames
    g = int(config.get("global_offset", 0) or 0)
    mix_min = int(config.get("mix_min_frames", 2) or 0)
    mix_max = int(float(config.get("mix_max_seconds", 10) or 0) * rate.base)
    clips: list[Clip] = []
    markers: list[Marker] = []
    current: dict | None = None
    open_dve: Marker | None = None

    def add_marker(ev: Event, frames: int, type_: int, label: str, color: str, note: str, duration: int = 1) -> Marker:
        m = Marker(index=len(markers) + 1, event_id=ev.id, frames=frames % day, type=type_,
                   label=label, color=color, note=note, clock=ev.clock, duration=max(1, duration))
        markers.append(m)
        return m

    def close(rec_out: int, still_open: bool = False) -> bool:
        nonlocal current
        if current is None:
            return False
        c, current = current, None
        duration = (rec_out - c["rec_in"]) % day
        if duration == 0 or duration > day // 2:   # leer oder rückwärts: verwerfen
            return False
        cam = camera_for(config, c["input"])
        off = int(cam.get("offset", 0) or 0)
        transition = c["transition"] if 0 < c["transition"] <= duration and clips \
            and clips[-1].rec_out == c["rec_in"] % day else 0
        clips.append(Clip(
            index=len(clips) + 1, input=c["input"], name=cam.get("name") or f"Eingang {c['input']}",
            reel=cam.get("reel") or f"IN{c['input']}", clip=cam.get("clip") or "", offset=off,
            rec_in=c["rec_in"] % day, rec_out=rec_out % day,
            src_in=(c["rec_in"] + off) % day, src_out=(rec_out + off) % day,
            duration=duration, open=still_open, clock=c["clock"], event_id=c["eid"], transition=transition))
        return True

    def start(ev: Event, at: int, after_cut: bool) -> None:
        nonlocal current
        current = {"input": ev.input, "rec_in": at, "clock": ev.clock, "eid": ev.id,
                   "transition": 0, "after_cut": after_cut}

    mtypes = config.get("markers", [])
    for ev in events:
        if ev.kind == "start":
            close(ev.frames)
            if ev.input is not None:
                start(ev, ev.frames, False)
        elif ev.kind == "cut":
            at = ev.frames + g
            if current is not None and (at - current["rec_in"]) % day > day // 2:
                at = current["rec_in"]     # Offset würde vor den Clip-Anfang führen
            closed = close(at)
            if ev.input is not None:
                start(ev, at, closed)
        elif ev.kind == "mixend":
            # Ende einer Überlagerung zweier Kameras: aus dem Schnitt davor wird eine Blende
            if current is not None and current["input"] == ev.input and current["after_cut"]:
                length = (ev.frames + g - current["rec_in"]) % day
                if length > day // 2 or length < mix_min:
                    pass                                   # praktisch gleichzeitig: harter Schnitt
                elif mix_max and length > mix_max:
                    add_marker(ev, current["rec_in"], -1, "Zwei Kameras rot", "red",
                               f"länger als {config.get('mix_max_seconds', 10)} s, als harter Schnitt exportiert", length)
                else:
                    current["transition"] = length
        elif ev.kind == "stop":
            close(ev.frames)
            open_dve = None
        elif ev.kind == "dve":
            open_dve = add_marker(ev, ev.frames + g, -1, "DVE", "red",
                                  (ev.note + ": " if ev.note else "") + "mehr als zwei Kameras rot, nicht abbildbar")
        elif ev.kind == "dveend":
            if open_dve is not None:
                open_dve.duration = max(1, (ev.frames + g - open_dve.frames) % day)
                open_dve = None
        elif ev.kind == "marker":
            t = mtypes[ev.marker] if ev.marker is not None and 0 <= ev.marker < len(mtypes) else {}
            add_marker(ev, ev.frames, ev.marker if ev.marker is not None else -1,
                       t.get("label", "Marker"), t.get("color", "blue"), ev.note)
    if current is not None and now_frames is not None:
        close(now_frames, still_open=True)
    return Timeline(rate, clips, markers)
