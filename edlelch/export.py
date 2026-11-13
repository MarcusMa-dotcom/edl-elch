"""Export der Schnittfolge und der Marker für die Schnittprogramme.

  Avid Media Composer : CMX-3600-EDL, ALE (Masterclips je Kamera), Marker-Liste
  Premiere Pro        : FCP-7-XML (oder EDL)
  DaVinci Resolve     : EDL oder FCP-7-XML, Marker-EDL
  Final Cut Pro       : FCPXML

Weiche Blenden (zwei Kameras gleichzeitig rot) werden als Überblendung ausgegeben:
in der EDL als D-Zeile, in den XML-Formaten als Cross Dissolve.

Multicam: FCP-7-XML und FCPXML gibt es wahlweise als Multicam-Sequenz. Jeder Schnitt ist dann
ein Stück desselben Multicam-Clips mit der protokollierten Kamera als aktivem Winkel. Im
Schnittprogramm lässt sich an jedem Schnitt die Kamera wechseln. Die Winkel sind alle Kameras
der Session, die Offsets der Kameras stecken in der Synchronisation der Winkel.

Die XML-Formate verweisen auf je eine Quelle pro Kamera, die bei 00:00:00:00
beginnt und 24 Stunden lang ist. Damit stimmen die In- und Out-Punkte mit dem
Timecode der ISO-Aufnahmen überein, ohne dass deren Anfang bekannt sein muss.
"""
from __future__ import annotations

import csv
import io
import re
import xml.etree.ElementTree as ET
from urllib.parse import quote

from .timeline import Clip, Timeline

FORMATS = {
    "edl": {"label": "EDL (CMX 3600)", "ext": "edl", "nle": "Avid, Resolve, Premiere", "suffix": ""},
    "fcp7xml": {"label": "FCP-7-XML", "ext": "xml", "nle": "Premiere, Resolve", "suffix": ""},
    "fcpxml": {"label": "FCPXML", "ext": "fcpxml", "nle": "Final Cut Pro", "suffix": ""},
    "ale": {"label": "ALE (Masterclips)", "ext": "ale", "nle": "Avid", "suffix": ""},
    "avid_markers": {"label": "Marker-Liste", "ext": "txt", "nle": "Avid", "suffix": "_Marker_Avid"},
    "resolve_markers": {"label": "Marker-EDL", "ext": "edl", "nle": "Resolve", "suffix": "_Marker_Resolve"},
    "csv": {"label": "Tabelle (CSV)", "ext": "csv", "nle": "Excel, Numbers", "suffix": ""},
}

RESOLVE_COLORS = {"green": "ResolveColorGreen", "red": "ResolveColorRed", "yellow": "ResolveColorYellow",
                  "blue": "ResolveColorBlue", "purple": "ResolveColorPurple"}
AVID_COLORS = {"green": "green", "red": "red", "yellow": "yellow", "blue": "blue", "purple": "magenta"}


def safe_name(name: str) -> str:
    return re.sub(r"[^\w\-. ]+", "_", name, flags=re.UNICODE).strip(" .") or "EDL-Elch"


MULTICAM_FORMATS = ("fcp7xml", "fcpxml")     # diese Formate können eine Multicam-Sequenz tragen


def render(fmt: str, name: str, tl: Timeline, multicam: bool = False) -> tuple[str, str]:
    """Liefert (Dateiname, Inhalt). multicam wirkt nur auf die Formate in MULTICAM_FORMATS."""
    if fmt not in FORMATS:
        raise KeyError(fmt)
    f = FORMATS[fmt]
    if multicam and fmt in MULTICAM_FORMATS:
        text = {"fcp7xml": fcp7xml_multicam, "fcpxml": fcpxml_multicam}[fmt](name, tl)
        return f"{safe_name(name)}_Multicam.{f['ext']}", text
    text = {"edl": edl, "fcp7xml": fcp7xml, "fcpxml": fcpxml, "ale": ale,
            "avid_markers": avid_markers, "resolve_markers": resolve_markers, "csv": table}[fmt](name, tl)
    return f"{safe_name(name)}{f['suffix']}.{f['ext']}", text


def angles(tl: Timeline) -> list[dict]:
    """Winkel der Multicam-Sequenz: alle Kameras der Session, dazu Eingänge, die geschnitten wurden,
    aber nicht eingerichtet sind. Sortiert nach Eingang."""
    found: dict[int, dict] = {}
    for cam in tl.cameras:
        i = int(cam.get("input", 0))
        found.setdefault(i, {"input": i, "name": cam.get("name") or f"Eingang {i}", "reel": cam.get("reel") or f"IN{i}",
                             "clip": cam.get("clip") or "", "offset": int(cam.get("offset", 0) or 0)})
    for c in tl.clips:
        found.setdefault(c.input, {"input": c.input, "name": c.name, "reel": c.reel, "clip": c.clip, "offset": c.offset})
    return [found[i] for i in sorted(found, key=lambda i: (i == 0, i))]      # Programm-Feed (0) zuletzt


def _fcm(tl: Timeline) -> str:
    return "FCM: DROP FRAME" if tl.rate.drop else "FCM: NON-DROP FRAME"


def _clip_name(c: Clip) -> str:
    return c.clip or c.name


# ---- CMX 3600 ----------------------------------------------------------------
def edl(name: str, tl: Timeline) -> str:
    unit = f" AT {tl.rate.base} FPS" if tl.factor > 1 else ""     # Offsets zählen in Bildern der Aufnahme
    tl = tl.listed()
    lines = [f"TITLE: {name}", _fcm(tl), ""]
    for i, c in enumerate(tl.clips):
        if c.transition:
            # Blende: erst die abgebende Quelle als Schnitt ohne Länge, dann die neue mit D und Dauer
            p = tl.clips[i - 1]
            lines.append(f"{c.index:03d}  {p.reel:<8} V     C        "
                         f"{tl.tc(p.src_out)} {tl.tc(p.src_out)} {tl.tc(c.rec_in)} {tl.tc(c.rec_in)}")
            lines.append(f"{c.index:03d}  {c.reel:<8} V     D    {c.transition:03d} "
                         f"{tl.tc(c.src_in)} {tl.tc(c.src_out)} {tl.tc(c.rec_in)} {tl.tc(c.rec_out)}")
            lines.append(f"* FROM CLIP NAME: {_clip_name(p)}")
            lines.append(f"* TO CLIP NAME: {_clip_name(c)}")
        else:
            lines.append(f"{c.index:03d}  {c.reel:<8} V     C        "
                         f"{tl.tc(c.src_in)} {tl.tc(c.src_out)} {tl.tc(c.rec_in)} {tl.tc(c.rec_out)}")
            lines.append(f"* FROM CLIP NAME: {_clip_name(c)}")
        if c.offset:
            lines.append(f"* EDL-ELCH OFFSET: {c.offset:+d} FRAMES{unit}")
    return "\r\n".join(lines) + "\r\n"


def resolve_markers(name: str, tl: Timeline) -> str:
    tl = tl.listed()
    lines = [f"TITLE: {name}", _fcm(tl), ""]
    for m in tl.markers:
        a, b = tl.tc(m.frames), tl.tc(m.frames + m.duration)
        text = m.label + (f": {m.note}" if m.note else "")
        lines.append(f"{m.index:03d}  001      V     C        {a} {b} {a} {b}  ")
        lines.append(f" |C:{RESOLVE_COLORS.get(m.color, 'ResolveColorBlue')} |M:{text} |D:{m.duration}")
        lines.append("")
    return "\r\n".join(lines) + "\r\n"


# ---- Avid ----------------------------------------------------------------------
def ale(name: str, tl: Timeline) -> str:
    unit = f" bei {tl.rate.base} Bildern" if tl.factor > 1 else ""
    tl = tl.listed()
    fps = {"23.976": "23.976", "24": "24", "25": "25", "29.97": "29.97", "29.97df": "29.97", "30": "30"}[tl.rate.key]
    out = ["Heading", "FIELD_DELIM\tTABS", "VIDEO_FORMAT\t1080", "AUDIO_FORMAT\t48khz", f"FPS\t{fps}", "",
           "Column", "Name\tTape\tStart\tEnd\tTracks\tComments", "", "Data"]
    if tl.clips:
        day = tl.rate.day_frames
        first = tl.clips[0].rec_in
        span = (tl.clips[-1].rec_out - first) % day
        seen: dict[int, Clip] = {}
        for c in tl.clips:
            seen.setdefault(c.input, c)
        for c in sorted(seen.values(), key=lambda c: c.input):
            start = (first + c.offset) % day
            out.append(f"{_clip_name(c)}\t{c.reel}\t{tl.tc(start)}\t{tl.tc(start + span)}\tV\t"
                       f"{c.name}, Offset {c.offset:+d} Frames{unit}")
    return "\r\n".join(out) + "\r\n"


def avid_markers(name: str, tl: Timeline) -> str:
    tl = tl.listed()
    rows = []
    for m in tl.markers:
        text = m.label + (f": {m.note}" if m.note else "")
        rows.append(f"EDL-Elch\t{tl.tc(m.frames)}\tV1\t{AVID_COLORS.get(m.color, 'blue')}\t{text}\t{m.duration}")
    return "\r\n".join(rows) + ("\r\n" if rows else "")


# ---- FCP 7 XML (Premiere, Resolve) -----------------------------------------------
def _sub(parent, tag, text=None, **attrs):
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = str(text)
    return el


def _rate_el(parent, tl: Timeline):
    r = _sub(parent, "rate")
    _sub(r, "timebase", tl.rate.base)
    _sub(r, "ntsc", "TRUE" if tl.rate.ntsc else "FALSE")


def _tc_el(parent, tl: Timeline, frames: int, reel: str | None = None):
    t = _sub(parent, "timecode")
    _rate_el(t, tl)
    _sub(t, "string", tl.tc_native(frames))
    _sub(t, "frame", frames)
    _sub(t, "displayformat", "DF" if tl.rate.drop else "NDF")
    if reel:
        _sub(_sub(t, "reel"), "name", reel)


def _sample(parent, tl: Timeline):
    sc = _sub(parent, "samplecharacteristics")
    _rate_el(sc, tl)
    _sub(sc, "width", 1920)
    _sub(sc, "height", 1080)
    _sub(sc, "anamorphic", "FALSE")
    _sub(sc, "pixelaspectratio", "square")
    _sub(sc, "fielddominance", "none")


def _span(tl: Timeline) -> tuple[int, int]:
    """Start der Sequenz und ihre Länge in Frames."""
    if not tl.clips:
        return 0, 0
    day = tl.rate.day_frames
    start = tl.clips[0].rec_in
    return start, (tl.clips[-1].rec_out - start) % day


def fcp7xml(name: str, tl: Timeline) -> str:
    day = tl.rate.day_frames
    start, length = _span(tl)
    root = ET.Element("xmeml", version="5")
    seq = _sub(root, "sequence", id="sequence-1")
    _sub(seq, "name", name)
    _sub(seq, "duration", length)
    _rate_el(seq, tl)
    _tc_el(seq, tl, start)
    media = _sub(seq, "media")
    video = _sub(media, "video")
    _sample(_sub(video, "format"), tl)
    track = _sub(video, "track")
    files: dict[int, str] = {}
    for i, c in enumerate(tl.clips):
        fade_in, fade_out = tl.incoming(i), tl.outgoing(i)
        pos = (c.rec_in - start) % day
        if fade_in:
            # Blende, die am Schnitt beginnt. Die Clips daneben tragen an dieser Kante -1,
            # ihr In/Out reicht bis zum anderen Ende der Blende.
            tr = _sub(track, "transitionitem")
            _sub(tr, "start", pos)
            _sub(tr, "end", pos + fade_in)
            _sub(tr, "alignment", "start")
            _rate_el(tr, tl)
            eff = _sub(tr, "effect")
            for tag, value in (("name", "Cross Dissolve"), ("effectid", "Cross Dissolve"),
                               ("effectcategory", "Dissolve"), ("effecttype", "transition"),
                               ("mediatype", "video"), ("wipecode", 0), ("wipeaccuracy", 100),
                               ("startratio", 0), ("endratio", 1), ("reverse", "FALSE")):
                _sub(eff, tag, value)
        item = _sub(track, "clipitem", id=f"clipitem-{c.index}")
        _sub(item, "name", _clip_name(c))
        _sub(item, "enabled", "TRUE")
        _sub(item, "duration", day)
        _rate_el(item, tl)
        _sub(item, "start", -1 if fade_in else pos)
        _sub(item, "end", -1 if fade_out else pos + c.duration)
        _sub(item, "in", c.src_in)
        _sub(item, "out", c.src_in + c.duration + fade_out)
        if c.input in files:
            _sub(item, "file", id=files[c.input])
        else:
            fid = files[c.input] = f"file-{c.input}"
            f = _sub(item, "file", id=fid)
            _sub(f, "name", _clip_name(c))
            _rate_el(f, tl)
            _sub(f, "duration", day)
            _tc_el(f, tl, 0, reel=c.reel)
            _sample(_sub(_sub(f, "media"), "video"), tl)
    _sub(track, "enabled", "TRUE")
    _sub(track, "locked", "FALSE")
    for m in tl.markers:
        pos = (m.frames - start) % day
        if pos > length:
            continue            # liegt außerhalb der Sequenz
        mk = _sub(seq, "marker")
        _sub(mk, "name", m.label)
        _sub(mk, "comment", m.note)
        _sub(mk, "in", pos)
        _sub(mk, "out", pos + m.duration if m.duration > 1 else -1)
    ET.indent(root, space="  ")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n'
            + ET.tostring(root, encoding="unicode") + "\n")


def fcp7xml_multicam(name: str, tl: Timeline) -> str:
    """FCP-7-XML mit Multiclip: jeder Schnitt ist ein Stück des Multiclips mit der aktiven Kamera.

    Im Multiclip liegen alle Kameras als Winkel, jede Datei ab ihrem ersten Bild. Premiere richtet
    die Winkel am Medienanfang aus und übernimmt keine Verschiebung innerhalb des Winkels (in
    Premiere Pro 2027 ausprobiert). Der Offset einer Kamera steckt deshalb im Timecode-Anfang ihrer
    Quelle: Die Quelle von Kamera i beginnt bei Vorlauf + Offset. Zur Zeit m im Multiclip zeigt der
    Winkel damit den Timecode Vorlauf + Offset + m, und der Schnitt bei Programm-Timecode T liegt
    im Multiclip bei T - Vorlauf. Der Vorlauf ist der größte negative Offset, damit kein
    Timecode-Anfang unter null fällt. Beim Verknüpfen mit „Timecode ausrichten“ bleibt das erhalten.
    """
    day = tl.rate.day_frames
    start, length = _span(tl)
    cams = angles(tl)
    lead = max([0] + [-c["offset"] for c in cams])
    root = ET.Element("xmeml", version="5")
    seq = _sub(root, "sequence", id="sequence-1")
    _sub(seq, "name", f"{name} Multicam")
    _sub(seq, "duration", length)
    _rate_el(seq, tl)
    _tc_el(seq, tl, start)
    media = _sub(seq, "media")
    video = _sub(media, "video")
    _sample(_sub(video, "format"), tl)
    track = _sub(video, "track")
    files: set[int] = set()

    def file_el(parent, cam: dict) -> None:
        fid = f"file-{cam['input']}"
        if cam["input"] in files:
            _sub(parent, "file", id=fid)
            return
        files.add(cam["input"])
        f = _sub(parent, "file", id=fid)
        _sub(f, "name", cam["clip"] or cam["name"])
        _rate_el(f, tl)
        _sub(f, "duration", day)
        _tc_el(f, tl, lead + cam["offset"], reel=cam["reel"])     # Offset der Kamera im Timecode-Anfang
        _sample(_sub(_sub(f, "media"), "video"), tl)

    for i, c in enumerate(tl.clips):
        fade_in, fade_out = tl.incoming(i), tl.outgoing(i)
        pos = (c.rec_in - start) % day
        if fade_in:
            tr = _sub(track, "transitionitem")
            _sub(tr, "start", pos)
            _sub(tr, "end", pos + fade_in)
            _sub(tr, "alignment", "start")
            _rate_el(tr, tl)
            eff = _sub(tr, "effect")
            for tag, value in (("name", "Cross Dissolve"), ("effectid", "Cross Dissolve"),
                               ("effectcategory", "Dissolve"), ("effecttype", "transition"),
                               ("mediatype", "video"), ("wipecode", 0), ("wipeaccuracy", 100),
                               ("startratio", 0), ("endratio", 1), ("reverse", "FALSE")):
                _sub(eff, tag, value)
        item = _sub(track, "clipitem", id=f"clipitem-{c.index}")
        _sub(item, "name", f"{name} Multicam")
        _sub(item, "enabled", "TRUE")
        _sub(item, "duration", day)
        _rate_el(item, tl)
        _sub(item, "start", -1 if fade_in else pos)
        _sub(item, "end", -1 if fade_out else pos + c.duration)
        _sub(item, "in", (c.rec_in - lead) % day)        # Zeit im Multiclip = Timecode des Programms - Vorlauf
        _sub(item, "out", (c.rec_in - lead) % day + c.duration + fade_out)
        mc = _sub(item, "multiclip", id=f"multiclip-{c.index}")
        _sub(mc, "name", f"{name} Multicam")
        _sub(mc, "collapsed", "FALSE")
        _sub(mc, "synctype", 1)                          # synchron über die In-Punkte der Winkel
        for cam in cams:
            angle = _sub(_sub(mc, "track"), "angle")
            if cam["input"] == c.input:
                _sub(angle, "activevideoangle", "TRUE")
            clip = _sub(angle, "clip", id=f"angle-{c.index}-{cam['input']}")
            _sub(clip, "name", cam["name"])
            _sub(clip, "duration", day)
            _rate_el(clip, tl)
            _sub(clip, "in", 0)
            _sub(clip, "out", day)
            inner = _sub(_sub(_sub(_sub(clip, "media"), "video"), "track"), "clipitem",
                         id=f"angleitem-{c.index}-{cam['input']}")
            _sub(inner, "name", cam["clip"] or cam["name"])
            _sub(inner, "duration", day)
            _rate_el(inner, tl)
            _sub(inner, "in", 0)
            _sub(inner, "out", day)
            _sub(inner, "start", 0)
            _sub(inner, "end", day)
            file_el(inner, cam)
    _sub(track, "enabled", "TRUE")
    _sub(track, "locked", "FALSE")
    for m in tl.markers:
        pos = (m.frames - start) % day
        if pos > length:
            continue
        mk = _sub(seq, "marker")
        _sub(mk, "name", m.label)
        _sub(mk, "comment", m.note)
        _sub(mk, "in", pos)
        _sub(mk, "out", pos + m.duration if m.duration > 1 else -1)
    ET.indent(root, space="  ")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n'
            + ET.tostring(root, encoding="unicode") + "\n")


# ---- FCPXML (Final Cut Pro) ----------------------------------------------------
FCP_FORMATS = {"23.976": "FFVideoFormat1080p2398", "24": "FFVideoFormat1080p24", "25": "FFVideoFormat1080p25",
               "29.97": "FFVideoFormat1080p2997", "29.97df": "FFVideoFormat1080p2997", "30": "FFVideoFormat1080p30",
               "50": "FFVideoFormat1080p50", "59.94": "FFVideoFormat1080p5994", "59.94df": "FFVideoFormat1080p5994",
               "60": "FFVideoFormat1080p60"}


def fcpxml_multicam(name: str, tl: Timeline) -> str:
    """FCPXML mit Multicam-Clip (Final Cut Pro, Resolve): Winkel je Kamera, Schnitte als mc-clip."""
    return fcpxml(name, tl, multicam=True)


def fcpxml(name: str, tl: Timeline, multicam: bool = False) -> str:
    rate = tl.rate
    day = rate.day_frames
    start, length = _span(tl)

    def t(frames: int) -> str:
        if rate.ntsc:
            return f"{frames * 1001}/{rate.base * 1000}s"
        return f"{frames}/{rate.base}s"

    tcfmt = "DF" if rate.drop else "NDF"

    root = ET.Element("fcpxml", version="1.9")
    res = _sub(root, "resources")
    _sub(res, "format", id="r1", name=FCP_FORMATS[rate.key], frameDuration=t(1), width="1920", height="1080")
    assets: dict[int, str] = {}
    cams = angles(tl) if multicam else [{"input": c.input, "name": _clip_name(c), "reel": c.reel, "clip": c.clip}
                                        for c in tl.clips]
    for cam in cams:
        if cam["input"] in assets:
            continue
        aid = assets[cam["input"]] = f"r{len(assets) + 2}"
        filename = cam["clip"] or f"{cam['reel']}.mov"
        a = _sub(res, "asset", id=aid, name=cam["clip"] or cam["name"], start="0s", duration=t(day),
                 hasVideo="1", format="r1", videoSources="1")
        _sub(a, "media-rep", kind="original-media", src="file:///EDL-Elch/" + quote(filename))
    mc_id = None
    if multicam:
        # Der Multicam-Clip läuft über 24 Stunden, seine Zeit ist der Timecode des Programms.
        # Jeder Winkel ist um den Offset seiner Kamera verschoben.
        mc_id = f"r{len(assets) + 2}"
        mc = _sub(_sub(res, "media", id=mc_id, name=f"{name} Multicam"), "multicam", format="r1",
                  tcStart="0s", tcFormat=tcfmt)
        for cam in cams:
            off = cam["offset"]
            ang = _sub(mc, "mc-angle", name=cam["name"], angleID=f"cam{cam['input']}")
            _sub(ang, "asset-clip", ref=assets[cam["input"]], name=cam["clip"] or cam["name"],
                 offset=t(max(0, -off)), start=t(max(0, off)), duration=t(day - abs(off)), tcFormat=tcfmt)
    lib = _sub(root, "library")
    event = _sub(lib, "event", name=name)
    project = _sub(event, "project", name=name)
    seq = _sub(project, "sequence", format="r1", duration=t(length), tcStart=t(start), tcFormat=tcfmt)
    spine = _sub(seq, "spine")

    def add_markers(el, lo: int, hi: int, local_start: int):
        """Marker mit Record-TC in [lo, hi) an das Element hängen (Zeit im Element)."""
        for m in tl.markers:
            pos = (m.frames - start) % day
            if lo <= pos < hi:
                _sub(el, "marker", start=t(local_start + pos - lo), duration=t(m.duration),
                     value=m.label, note=m.note)

    dissolve = None
    if any(c.transition for c in tl.clips):
        dissolve = f"r{len(assets) + 2 + (1 if multicam else 0)}"
        _sub(res, "effect", id=dissolve, name="Cross Dissolve", uid="FxPlug:4731E73A-8DAC-4113-9A30-AE85B1761265")

    cursor = 0
    for i, c in enumerate(tl.clips):
        # Final Cut legt die Schnittkante in die Mitte der Blende: Die Kante wandert um die
        # halbe Blendendauer nach hinten, die Blende selbst deckt genau die geloggte Zeit ab.
        shift_in, shift_out = tl.incoming(i) // 2, tl.outgoing(i) // 2
        pos = (c.rec_in - start) % day
        lo, hi = pos + shift_in, pos + c.duration + shift_out
        if lo > cursor:        # Lücke zwischen zwei Aufnahmen
            gap = _sub(spine, "gap", name="Pause", offset=t(start + cursor), start=t(0), duration=t(lo - cursor))
            add_markers(gap, cursor, lo, 0)
        if c.transition:
            tr = _sub(spine, "transition", name="Cross Dissolve", offset=t(start + pos), duration=t(c.transition))
            _sub(tr, "filter-video", ref=dissolve, name="Cross Dissolve")
        if multicam:
            clip = _sub(spine, "mc-clip", ref=mc_id, name=f"{name} Multicam", offset=t(start + lo),
                        start=t(c.rec_in + shift_in), duration=t(hi - lo))
            _sub(clip, "mc-source", angleID=f"cam{c.input}", srcEnable="all")
            add_markers(clip, lo, hi, c.rec_in + shift_in)
        else:
            clip = _sub(spine, "asset-clip", ref=assets[c.input], name=_clip_name(c), offset=t(start + lo),
                        start=t(c.src_in + shift_in), duration=t(hi - lo), tcFormat=tcfmt)
            add_markers(clip, lo, hi, c.src_in + shift_in)
        cursor = hi
    ET.indent(root, space="  ")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE fcpxml>\n'
            + ET.tostring(root, encoding="unicode") + "\n")


# ---- Tabelle -------------------------------------------------------------------
def table(name: str, tl: Timeline) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    w.writerow(["Art", "Nr", "Kamera/Marker", "Reel", "Record In", "Record Out", "Source In", "Source Out",
                "Dauer (Frames)", "Offset (Frames)", "Blende (Frames)", "Uhr", "Notiz"])
    for c in tl.clips:
        w.writerow(["Schnitt", c.index, c.name, c.reel, tl.tc(c.rec_in), tl.tc(c.rec_out),
                    tl.tc(c.src_in), tl.tc(c.src_out), c.duration, c.offset, c.transition or "", c.clock, ""])
    for m in tl.markers:
        w.writerow(["Marker" if m.type >= 0 else "Hinweis", m.index, m.label, "", tl.tc(m.frames),
                    tl.tc(m.frames + m.duration) if m.duration > 1 else "", "", "",
                    m.duration if m.duration > 1 else "", "", "", m.clock, m.note])
    return "﻿" + buf.getvalue()
