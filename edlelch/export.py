"""Export der Schnittfolge und der Marker für die Schnittprogramme.

  Avid Media Composer : CMX-3600-EDL, ALE (Masterclips je Kamera), Marker-Liste
  Premiere Pro        : FCP-7-XML (oder EDL)
  DaVinci Resolve     : EDL oder FCP-7-XML, Marker-EDL
  Final Cut Pro       : FCPXML

Weiche Blenden (zwei Kameras gleichzeitig rot) werden als Überblendung ausgegeben:
in der EDL als D-Zeile, in den XML-Formaten als Cross Dissolve.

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


def render(fmt: str, name: str, tl: Timeline) -> tuple[str, str]:
    """Liefert (Dateiname, Inhalt)."""
    if fmt not in FORMATS:
        raise KeyError(fmt)
    f = FORMATS[fmt]
    text = {"edl": edl, "fcp7xml": fcp7xml, "fcpxml": fcpxml, "ale": ale,
            "avid_markers": avid_markers, "resolve_markers": resolve_markers, "csv": table}[fmt](name, tl)
    return f"{safe_name(name)}{f['suffix']}.{f['ext']}", text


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


# ---- FCPXML (Final Cut Pro) ----------------------------------------------------
FCP_FORMATS = {"23.976": "FFVideoFormat1080p2398", "24": "FFVideoFormat1080p24", "25": "FFVideoFormat1080p25",
               "29.97": "FFVideoFormat1080p2997", "29.97df": "FFVideoFormat1080p2997", "30": "FFVideoFormat1080p30",
               "50": "FFVideoFormat1080p50", "59.94": "FFVideoFormat1080p5994", "59.94df": "FFVideoFormat1080p5994",
               "60": "FFVideoFormat1080p60"}


def fcpxml(name: str, tl: Timeline) -> str:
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
    for c in tl.clips:
        if c.input in assets:
            continue
        aid = assets[c.input] = f"r{len(assets) + 2}"
        filename = c.clip or f"{c.reel}.mov"
        a = _sub(res, "asset", id=aid, name=_clip_name(c), start="0s", duration=t(day),
                 hasVideo="1", format="r1", videoSources="1")
        _sub(a, "media-rep", kind="original-media", src="file:///EDL-Elch/" + quote(filename))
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
        dissolve = f"r{len(assets) + 2}"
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
