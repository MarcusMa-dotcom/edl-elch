"""Aufnahmeformat mit doppelter Bildrate: 50p bei 25er Timecode, 59,94p bei 29,97, 60p bei 30."""
import json
import sqlite3
import time
import xml.etree.ElementTree as ET

import pytest

from edlelch import export
from edlelch.clock import MasterClock
from edlelch.engine import Engine
from edlelch.ltc.generator import generate
from edlelch.store import DEFAULT_CONFIG, Event, Store
from edlelch.timecode import (RATES, doubled, frames_to_parts, frames_to_tc, parts_to_frames, record_factor,
                              tc_to_frames)
from edlelch.timeline import build_timeline

R25 = RATES["25"]
T0 = tc_to_frames("10:00:00:00", R25)


def ev(i, kind, frames, frac=0.0, rate="25", **kw):
    return Event(i, 1, kind, frames, rate, "locked", 0.0, frac=frac, **kw)


def cfg(**kw):
    c = json.loads(json.dumps(DEFAULT_CONFIG))
    c.update(kw)
    return c


def show():
    """Start, Schnitt im ersten Bild, Schnitt im zweiten Bild, Marker im zweiten Bild, Stopp."""
    return [ev(1, "start", T0, 0.1, input=1),
            ev(2, "cut", T0 + 50, 0.2, input=2),
            ev(3, "cut", T0 + 100, 0.7, input=3),
            ev(4, "marker", T0 + 110, 0.9, marker=0, note="x"),
            ev(5, "stop", T0 + 150, 0.0)]


# ---- Timecode --------------------------------------------------------------
def test_doubled_rates_count_like_the_timecode():
    r50 = doubled(R25)
    assert (r50.key, r50.base, r50.fps, r50.day_frames) == ("50", 50, 50.0, 2 * R25.day_frames)
    assert frames_to_tc(2 * T0 + 49, r50) == "10:00:00:49"
    ltc, rec = RATES["29.97df"], doubled(RATES["29.97df"])
    assert rec.day_frames == 2 * ltc.day_frames and abs(rec.fps - 59.94) < 0.001
    for n in list(range(0, 300000, 13)) + [3599, 3600, 3601, 35963, 35964, rec.day_frames - 1]:
        h, m, s, f = frames_to_parts(n, rec)
        assert parts_to_frames(h, m, s, f, rec) == n
        assert frames_to_parts(n // 2, ltc) == (h, m, s, f // 2)      # gleiche Stelle, halbe Bildnummer
    assert frames_to_tc(3599, rec) == "00:00:59;59" and frames_to_tc(3600, rec) == "00:01:00;04"   # vier Nummern fallen weg


def test_record_format_must_fit_the_timecode():
    assert record_factor("tc", R25) == (1, "") and record_factor(None, R25) == (1, "")
    assert record_factor("50", R25) == (2, "")
    assert record_factor("59.94", RATES["29.97df"]) == (2, "") and record_factor("59.94", RATES["29.97"]) == (2, "")
    assert record_factor("60", RATES["30"]) == (2, "")
    factor, problem = record_factor("50", RATES["29.97"])
    assert factor == 1 and "50p" in problem and "25 fps" in problem
    assert record_factor("60", R25)[1] and record_factor("17", R25)[1]


# ---- Uhr -------------------------------------------------------------------
def test_clock_reports_the_position_inside_the_frame():
    clock = MasterClock()
    t0 = 1000.0
    for i in range(5):
        clock.observe(t0 + i / 25, T0 + i, R25)
    for part in (0.0, 0.25, 0.5, 0.75, 0.96):
        r = clock.read(t0 + (10 + part) / 25)
        assert r.frames == T0 + 10 and abs(r.frac - part) < 0.001
    assert 0.0 <= MasterClock().read().frac < 1.0                     # ohne LTC: Rechnerzeit


def test_audio_chain_resolves_half_frames():
    """Echter Decoder-Weg: Die Lage im Bild stimmt auf wenige Hundertstel."""
    from test_app import run_reader
    clock, _, t0 = run_reader(generate(T0, 150, R25, 48000), 48000, jitter=0.002)
    for k in (20, 77, 140):
        for part in (0.25, 0.75):
            r = clock.read(t0 + (k + part) / 25)
            assert r.frames == T0 + k and abs(r.frac - part) < 0.08, (k, part, r.frac)


# ---- Timeline --------------------------------------------------------------
def test_same_events_at_timecode_rate_and_at_50p():
    tl = build_timeline(show(), cfg())
    assert (tl.factor, tl.rate.key) == (1, "25")
    assert [(c.rec_in - T0, c.rec_out - T0) for c in tl.clips] == [(0, 50), (50, 100), (100, 150)]
    tl = build_timeline(show(), cfg(record_fps="50"))
    assert (tl.factor, tl.rate.key, tl.tc_rate.key, tl.problem) == (2, "50", "25", "")
    assert [(c.rec_in - 2 * T0, c.rec_out - 2 * T0) for c in tl.clips] == [(0, 100), (100, 201), (201, 300)]
    assert [c.duration for c in tl.clips] == [100, 101, 99]
    assert tl.markers[0].frames == 2 * (T0 + 110) + 1
    assert tl.tc(tl.clips[1].rec_in) == "10:00:02:00" and tl.tc(tl.clips[2].rec_in) == "10:00:04:00+1"
    assert tl.tc_native(tl.clips[2].rec_in) == "10:00:04:01" and tl.tc_native(tl.markers[0].frames) == "10:00:04:21"


def test_offsets_count_in_recorded_frames():
    c = cfg(record_fps="50", global_offset=-1)
    c["cameras"][2]["offset"] = -1                                    # Framesynchronizer: ein 50p-Bild
    tl = build_timeline(show(), c)
    third = tl.clips[2]
    assert third.rec_in == 2 * (T0 + 100) and third.src_in == third.rec_in - 1     # 201 - 1 global, dann -1 Kamera
    assert tl.clips[1].rec_in == 2 * (T0 + 50) - 1


def test_old_events_without_position_fall_on_the_first_frame():
    events = [ev(1, "start", T0, None, input=1), ev(2, "cut", T0 + 10, None, input=2), ev(3, "stop", T0 + 20, None)]
    tl = build_timeline(events, cfg(record_fps="50"))
    assert [(c.rec_in - 2 * T0, c.rec_out - 2 * T0) for c in tl.clips] == [(0, 20), (20, 40)]


def test_wrong_format_is_reported_and_ignored():
    events = [ev(1, "start", 1000, 0.6, rate="29.97", input=1), ev(2, "stop", 1100, 0.6, rate="29.97")]
    tl = build_timeline(events, cfg(record_fps="50"))
    assert tl.factor == 1 and tl.rate.key == "29.97" and "passt nicht" in tl.problem
    assert tl.clips[0].duration == 100


def test_listed_timeline_keeps_cuts_gapless():
    c = cfg(record_fps="50")
    c["cameras"][1]["offset"] = 1
    events = show() + []
    events.insert(3, ev(9, "mixend", T0 + 106, 0.7, input=3))         # Blende über 12 Bilder bei 50p
    tl = build_timeline(events, c)
    assert tl.clips[2].transition == 12
    lst = tl.listed()
    assert (lst.factor, lst.rate.key) == (1, "25")
    assert [(x.rec_in - T0, x.rec_out - T0) for x in lst.clips] == [(0, 50), (50, 100), (100, 150)]
    assert all(x.src_out - x.src_in == x.rec_out - x.rec_in == x.duration for x in lst.clips)
    assert lst.clips[2].transition == 6 and lst.markers[0].frames == T0 + 110
    assert build_timeline(show(), cfg()).listed().clips == build_timeline(show(), cfg()).clips


# ---- Export ----------------------------------------------------------------
def test_xml_is_frame_exact_at_50_and_lists_use_the_timecode_count():
    c = cfg(record_fps="50")
    c["cameras"][2]["offset"] = -1
    tl = build_timeline(show(), c)
    root = ET.fromstring(export.fcp7xml("Show", tl).split("<!DOCTYPE xmeml>")[1])
    seq = root.find("sequence")
    assert seq.findtext("rate/timebase") == "50" and seq.findtext("rate/ntsc") == "FALSE"
    assert seq.findtext("timecode/string") == "10:00:00:00" and seq.findtext("timecode/frame") == str(2 * T0)
    items = seq.findall("media/video/track/clipitem")
    assert [(i.findtext("start"), i.findtext("end")) for i in items] == [("0", "100"), ("100", "201"), ("201", "300")]
    assert items[2].findtext("in") == str(2 * (T0 + 100) + 1 - 1) and items[2].findtext("file/rate/timebase") == "50"
    assert seq.find("marker").findtext("in") == "221"
    fx = export.fcpxml("Show", tl)
    assert 'frameDuration="1/50s"' in fx and "FFVideoFormat1080p50" in fx and 'duration="101/50s"' in fx
    edl = export.edl("Show", tl)
    assert "10:00:02:00 10:00:04:00 10:00:02:00 10:00:04:00" in edl      # 25er Zählung, ohne Bild 25 bis 49
    assert "+1" not in edl.replace("OFFSET: -1", "") and "* EDL-ELCH OFFSET: -1 FRAMES AT 50 FPS" in edl
    assert "FPS\t25" in export.ale("Show", tl)
    assert "10:00:04:10\t" in export.avid_markers("Show", tl)
    assert "10:00:04:00+1" in export.table("Show", tl)
    for fmt in export.FORMATS:
        assert export.render(fmt, "Show", tl)[1]
    tl60 = build_timeline([ev(1, "start", 1800, 0.6, rate="29.97df", input=1), ev(2, "stop", 3600, 0.1, rate="29.97df")],
                          cfg(record_fps="59.94"))
    x = ET.fromstring(export.fcp7xml("Show", tl60).split("<!DOCTYPE xmeml>")[1]).find("sequence")
    assert (x.findtext("rate/timebase"), x.findtext("rate/ntsc"), x.findtext("timecode/displayformat")) == ("60", "TRUE", "DF")
    assert x.findtext("timecode/string") == frames_to_tc(3601, doubled(RATES["29.97df"]))
    assert "FFVideoFormat1080p5994" in export.fcpxml("Show", tl60)


# ---- Engine und Speicher ---------------------------------------------------
def test_engine_stores_the_position_and_checks_the_format(tmp_path):
    e = Engine(tmp_path, audio=False)                                 # Rechnerzeit mit 25 Bildern
    c = e.config()
    assert c["record_fps"] == "tc" and e.state()["format"]["factor"] == 1
    c["record_fps"] = "60"
    e.save_config(c)
    assert "passt nicht" in e.state()["format"]["problem"]
    with pytest.raises(RuntimeError, match="60p"):
        e.start_recording()
    c["record_fps"] = "50"
    e.save_config(c)
    assert e.state()["format"] == {"record_fps": "50", "label": "50p", "factor": 2, "problem": ""}
    e.on_program(1)
    e.start_recording()
    time.sleep(0.2)
    e.on_program(2)
    e.add_marker(0)
    time.sleep(0.2)
    e.stop_recording()
    events = e.store.events(e.session_id)
    assert all(x.frac is not None and 0.0 <= x.frac < 1.0 for x in events)
    d = e.detail()
    assert d["format"]["factor"] == 2 and d["format"]["rate_label"] == "50 fps" and d["format"]["tc_rate_label"] == "25 fps"
    assert [x["key"] for x in d["format"]["choices"]] == ["tc", "50", "59.94", "60"]
    cut = events[1]
    assert d["clips"][1]["rec_in"] == cut.frames * 2 + (1 if cut.frac >= 0.5 else 0)
    c["record_fps"] = "tc"                                            # nach der Aufnahme umstellen
    e.save_config(c)
    assert e.detail()["clips"][1]["rec_in"] == cut.frames and e.detail()["format"]["factor"] == 1
    data = e.store.dump_session(e.session_id)                         # Session-Datei behält die Lage im Bild
    new = e.import_session(data)
    assert [x.frac for x in e.store.events(new)] == [x.frac for x in events]
    e.new_session("Nächste")
    assert e.config()["record_fps"] == "tc"
    e.shutdown()


def test_database_from_an_older_version_is_upgraded(tmp_path):
    db = sqlite3.connect(tmp_path / "edlelch.sqlite")
    db.executescript("""
        CREATE TABLE sessions(id INTEGER PRIMARY KEY, name TEXT NOT NULL, created REAL NOT NULL, config TEXT NOT NULL);
        CREATE TABLE events(id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL, kind TEXT NOT NULL,
            frames INTEGER NOT NULL, rate TEXT NOT NULL, clock TEXT NOT NULL, wall REAL NOT NULL,
            input INTEGER, marker INTEGER, note TEXT NOT NULL DEFAULT '', deleted INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO sessions VALUES(1, 'Alt', 0, '{}');
        INSERT INTO events(session_id, kind, frames, rate, clock, wall, input) VALUES(1, 'start', 100, '25', 'locked', 0, 1);
        INSERT INTO events(session_id, kind, frames, rate, clock, wall) VALUES(1, 'stop', 200, '25', 'locked', 0);
    """)
    db.commit()
    db.close()
    s = Store(tmp_path / "edlelch.sqlite")
    assert [x.frac for x in s.events(1)] == [None, None]
    s.add_event(1, "marker", 150, "25", "locked", marker=0, frac=0.75)
    assert s.events(1)[-1].frac == 0.75
    s.close()
    Store(tmp_path / "edlelch.sqlite").close()                        # zweites Öffnen: Spalte gibt es schon
