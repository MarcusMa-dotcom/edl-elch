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

from dataclasses import dataclass, field, replace

from .store import PROGRAM_INPUT, Event
from .timecode import DEFAULT_RATE, RATES, Rate, doubled, frames_to_tc, record_factor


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
    segment: int = 1         # Abschnitt mit durchgehendem Timecode (neu bei jedem Start und jedem Timecode-Sprung)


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
    segment: int = 1


@dataclass
class Timeline:
    """Schnittfolge. Alle Framezahlen zählen in Bildern von rate.

    Normalerweise ist rate die Rate des Timecodes. Nimmt die Kamera mit doppelter Bildrate auf
    (50p bei 25er Timecode), ist factor 2 und rate die Rate der Aufnahme: Die Schnitte sind dann
    auf das einzelne Bild genau, tc_rate bleibt die Rate des Timecodes.
    """
    rate: Rate
    clips: list[Clip]
    markers: list[Marker]
    tc_rate: Rate | None = None
    factor: int = 1
    problem: str = ""        # gewähltes Aufnahmeformat passt nicht zum Timecode
    cameras: list[dict] = field(default_factory=list)    # alle Kameras der Session, auch ungenutzte
    segments: list[dict] = field(default_factory=list)   # Abschnitte mit durchgehendem Timecode
    problems: list[str] = field(default_factory=list)    # Timecode-Sprünge, rückwärts laufende oder doppelte Bereiche
    jumps: int = 0                                       # Timecode-Sprünge während der Aufnahme
    origins: dict = field(default_factory=dict)          # Abschnitt -> wie er begann ("start" oder "jump")

    def __post_init__(self):
        if self.tc_rate is None:
            self.tc_rate = self.rate

    def tc(self, frames: int) -> str:
        """Timecode in der Zählung des LTC. Das zweite Bild einer Nummer trägt den Zusatz +1."""
        if self.factor == 1:
            return frames_to_tc(frames, self.rate)
        frames %= self.rate.day_frames
        return frames_to_tc(frames // self.factor, self.tc_rate) + ("+1" if frames % self.factor else "")

    def tc_native(self, frames: int) -> str:
        """Timecode in der Zählung der Aufnahme (bei 50p laufen die Bilder von 00 bis 49)."""
        return frames_to_tc(frames, self.rate)

    def listed(self) -> "Timeline":
        """Dieselbe Schnittfolge im Raster des Timecodes, für Listen wie EDL und ALE.

        Diese Formate kennen nur 24, 25 oder 30 Bilder. Jeder Punkt fällt auf die Timecode-Nummer,
        in der er liegt. Die Schnitte bleiben lückenlos, die Dauer von Quelle und Programm gleich.
        """
        if self.factor == 1:
            return self
        k, day = self.factor, self.tc_rate.day_frames
        clips: list[Clip] = []
        for c in self.clips:
            rec_in, rec_out = c.rec_in // k, c.rec_out // k
            duration = (rec_out - rec_in) % day
            if duration == 0:                     # kürzer als ein Timecode-Bild
                continue
            src_in = c.src_in // k
            transition = min(duration, max(1, round(c.transition / k))) if c.transition and clips \
                and clips[-1].rec_out == rec_in else 0
            clips.append(replace(c, index=len(clips) + 1, rec_in=rec_in, rec_out=rec_out, src_in=src_in,
                                 src_out=(src_in + duration) % day, duration=duration, transition=transition))
        markers = [replace(m, frames=m.frames // k, duration=max(1, -(-m.duration // k))) for m in self.markers]
        tl = Timeline(self.tc_rate, clips, markers, self.tc_rate, 1, self.problem, self.cameras,
                      origins=self.origins, jumps=self.jumps)
        return analyse(tl)

    def incoming(self, i: int) -> int:
        """Dauer der Blende, mit der Clip i beginnt (0 = Schnitt)."""
        return self.clips[i].transition

    def outgoing(self, i: int) -> int:
        """Dauer der Blende, mit der Clip i endet (0 = Schnitt)."""
        return self.clips[i + 1].transition if i + 1 < len(self.clips) else 0

    def frames_of(self, tc: str) -> int:
        """Timecode in der Zählung des LTC -> Framezahl dieser Timeline (bei 50p das erste der beiden Bilder)."""
        from .timecode import tc_to_frames
        return tc_to_frames(tc, self.tc_rate) * self.factor


def analyse(tl: Timeline) -> Timeline:
    """Abschnitte mit durchgehendem Timecode bestimmen und alles nennen, was ein Schnittprogramm stören kann.

    Ein Schnittprogramm legt jeden Schnitt an die Stelle seines Record-Timecodes. Das geht nur gut, wenn der
    Timecode über die ganze Session vorwärts läuft. Springt er zurück oder kommt ein Bereich doppelt vor,
    landen Clips übereinander oder in falscher Reihenfolge, und in den ISO-Aufnahmen ist nicht mehr eindeutig,
    welches Bild zu einem Timecode gehört.
    """
    day = tl.rate.day_frames
    segments: list[dict] = []
    for number in sorted({c.segment for c in tl.clips}):
        clips = [c for c in tl.clips if c.segment == number]
        wraps = any(c.rec_out < c.rec_in for c in clips) or any(b.rec_in < a.rec_in for a, b in zip(clips, clips[1:]))
        start, end = clips[0].rec_in, clips[-1].rec_out
        segments.append({"number": number, "origin": tl.origins.get(number, "start"), "start": start, "end": end,
                         "duration": (end - start) % day, "clips": len(clips), "midnight": wraps,
                         "markers": sum(1 for m in tl.markers if m.segment == number and m.type >= 0),
                         "open": clips[-1].open})
    problems: list[str] = []
    if tl.jumps:
        problems.append(f"{tl.jumps} Timecode-{'Sprung' if tl.jumps == 1 else 'Sprünge'} während der Aufnahme. "
                        "An jeder Sprungstelle ist der laufende Clip geteilt und ein neuer Abschnitt beginnt. "
                        "Schnitte unmittelbar an der Sprungstelle können um bis zu drei Bilder ungenau sein.")
    for a, b in zip(segments, segments[1:]):
        if not a["midnight"] and not b["midnight"] and b["start"] < a["end"] and b["end"] > a["start"]:
            problems.append(f"Abschnitt {b['number']} ({tl.tc(b['start'])} bis {tl.tc(b['end'])}) überschneidet sich mit "
                            f"Abschnitt {a['number']} ({tl.tc(a['start'])} bis {tl.tc(a['end'])}): Derselbe Timecode kommt "
                            "doppelt vor. Im Schnittprogramm lägen diese Clips übereinander, und in den ISO-Aufnahmen ist "
                            "der Timecode nicht mehr eindeutig.")
        elif not a["midnight"] and b["start"] < a["end"]:
            problems.append(f"Abschnitt {b['number']} beginnt bei {tl.tc(b['start'])}, also vor dem Ende von Abschnitt "
                            f"{a['number']} ({tl.tc(a['end'])}): Der Timecode läuft rückwärts. In einer gemeinsamen Sequenz "
                            "stünden die Abschnitte in falscher Reihenfolge.")
    for seg in segments:
        if seg["midnight"]:
            problems.append(f"Abschnitt {seg['number']} läuft über Mitternacht: Der Timecode springt von 23:59:59 auf "
                            "00:00:00. Eine EDL kann das nicht darstellen, die Schnitte nach Mitternacht lägen vor den anderen.")
    tl.segments, tl.problems = segments, problems
    return tl


def select(tl: Timeline, segment: int | None = None, tc_from: str | None = None, tc_to: str | None = None) -> Timeline:
    """Nur einen Abschnitt und/oder einen Timecode-Bereich der Timeline (Von einschließlich, Bis ausschließlich).

    Clips, die über die Grenzen ragen, werden dort beschnitten. Ihr Quell-Timecode wandert mit.
    """
    if segment is None and not tc_from and not tc_to:
        return tl
    if segment is not None and segment not in {c.segment for c in tl.clips}:
        raise ValueError(f"Den Abschnitt {segment} gibt es in dieser Session nicht")
    lo = tl.frames_of(tc_from) if tc_from else None
    hi = tl.frames_of(tc_to) if tc_to else None
    if lo is not None and hi is not None and hi <= lo:
        raise ValueError("Der Bereich ist leer: „Bis“ muss nach „Von“ liegen")
    clips: list[Clip] = []
    for c in tl.clips:
        if segment is not None and c.segment != segment:
            continue
        if c.rec_out < c.rec_in and (lo is not None or hi is not None):
            continue                                  # Clip über Mitternacht: mit einem Bereich nicht eindeutig
        start = c.rec_in if lo is None else max(c.rec_in, lo)
        end = c.rec_out if hi is None or c.rec_out < c.rec_in else min(c.rec_out, hi)
        if (lo is not None or hi is not None) and end <= start:
            continue
        cut = start - c.rec_in                        # so viel fällt am Anfang weg
        duration = c.duration if end == c.rec_out and cut == 0 else end - start
        clips.append(replace(c, index=len(clips) + 1, rec_in=start, rec_out=end, src_in=c.src_in + cut,
                             src_out=c.src_in + cut + duration, duration=duration,
                             open=c.open and end == c.rec_out,
                             transition=c.transition if cut == 0 and clips and clips[-1].rec_out == start
                             and c.transition <= duration else 0))
    markers = [replace(m, index=0) for m in tl.markers
               if (segment is None or m.segment == segment)
               and (lo is None or m.frames >= lo) and (hi is None or m.frames < hi)]
    for i, m in enumerate(markers):
        m.index = i + 1
    kept = {c.segment for c in clips}
    jumps = sum(1 for n in kept if tl.origins.get(n) == "jump" and (n - 1) in kept)
    out = Timeline(tl.rate, clips, markers, tl.tc_rate, tl.factor, tl.problem, tl.cameras,
                   origins=tl.origins, jumps=jumps)
    return analyse(out)


def camera_for(config: dict, input_id: int) -> dict:
    if int(input_id) == PROGRAM_INPUT:
        prog = config.get("program") or {}
        return {"input": PROGRAM_INPUT, "name": prog.get("name") or "Programm", "reel": prog.get("reel") or "PGM",
                "clip": prog.get("clip") or "", "offset": int(prog.get("offset", 0) or 0)}
    for cam in config.get("cameras", []):
        if int(cam.get("input", -1)) == int(input_id):
            return cam
    return {"input": input_id, "name": f"Eingang {input_id}", "reel": f"IN{input_id}", "clip": "", "offset": 0}


def build_timeline(events: list[Event], config: dict, now_frames: int | None = None,
                   now_frac: float = 0.0) -> Timeline:
    tc_rate = DEFAULT_RATE
    for ev in events:
        tc_rate = RATES.get(ev.rate, DEFAULT_RATE)
        break
    factor, problem = record_factor(config.get("record_fps", "tc"), tc_rate) if events else (1, "")
    rate = tc_rate
    if factor == 2:
        # Aufnahme mit doppelter Bildrate: Jede Timecode-Nummer gilt für zwei Bilder. Die Lage des
        # Ereignisses im Timecode-Bild entscheidet, ob es auf das erste oder das zweite fiel.
        rate = doubled(tc_rate)
        events = [replace(ev, frames=ev.frames * 2 + (1 if (ev.frac or 0.0) >= 0.5 else 0)) for ev in events]
        if now_frames is not None:
            now_frames = now_frames * 2 + (1 if now_frac >= 0.5 else 0)
    day = rate.day_frames
    g = int(config.get("global_offset", 0) or 0)
    mix_min = int(config.get("mix_min_frames", 2) or 0)
    mix_max = int(float(config.get("mix_max_seconds", 10) or 0) * rate.base)
    clips: list[Clip] = []
    markers: list[Marker] = []
    current: dict | None = None
    open_dve: Marker | None = None
    segment = 0                           # laufender Abschnitt mit durchgehendem Timecode
    origins: dict[int, str] = {}
    jumps = 0
    jump_from: int | None = None          # Stand vor dem letzten Sprung
    jump_cam: int | None = None           # Kamera, die beim Sprung auf Sendung war

    def add_marker(ev: Event, frames: int, type_: int, label: str, color: str, note: str, duration: int = 1) -> Marker:
        m = Marker(index=len(markers) + 1, event_id=ev.id, frames=frames % day, type=type_,
                   label=label, color=color, note=note, clock=ev.clock, duration=max(1, duration),
                   segment=max(1, segment))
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
            duration=duration, open=still_open, clock=c["clock"], event_id=c["eid"], transition=transition,
            segment=c["segment"]))
        return True

    def start(ev: Event, at: int, after_cut: bool, input_id: int | None = None) -> None:
        nonlocal current
        current = {"input": ev.input if input_id is None else input_id, "rec_in": at, "clock": ev.clock, "eid": ev.id,
                   "transition": 0, "after_cut": after_cut, "segment": max(1, segment)}

    mtypes = config.get("markers", [])
    for ev in events:
        if ev.kind == "start":
            segment += 1                  # jede Aufnahme ist ein eigener Abschnitt
            origins[segment] = "start"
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
        elif ev.kind == "jumpout":
            # Timecode-Sprung: Der laufende Clip endet beim Stand vor dem Sprung …
            jump_from = ev.frames
            jump_cam = current["input"] if current is not None else None
            close(ev.frames)
            open_dve = None
        elif ev.kind == "jumpin":
            # … und läuft in einem neuen Abschnitt beim neuen Stand mit derselben Kamera weiter.
            segment += 1
            origins[segment] = "jump"
            jumps += 1
            cam = ev.input if ev.input is not None else jump_cam
            if cam is not None:
                start(ev, ev.frames, False, cam)
            add_marker(ev, ev.frames, -1, "Timecode-Sprung", "red",
                       (f"von {frames_to_tc((jump_from % day) // factor, tc_rate)} " if jump_from is not None else "")
                       + f"auf {frames_to_tc((ev.frames % day) // factor, tc_rate)}, Abschnitt {segment} beginnt")
            jump_from = jump_cam = None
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
    cameras = [dict(c) for c in config.get("cameras", [])]
    if (config.get("program") or {}).get("enabled"):
        cameras.append(camera_for(config, PROGRAM_INPUT))     # Programm-Feed als weitere Quelle
    return analyse(Timeline(rate, clips, markers, tc_rate, factor, problem, cameras, origins=origins, jumps=jumps))
