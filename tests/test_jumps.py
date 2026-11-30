"""Timecode-Sprünge, Abschnitte, Export nach Abschnitt und Timecode-Bereich."""
import json
import time

import numpy as np
import pytest

from edlelch import export
from edlelch.clock import MasterClock
from edlelch.engine import Engine
from edlelch.ltc.generator import generate
from edlelch.server import create_app
from edlelch.store import DEFAULT_CONFIG, Event
from edlelch.timecode import RATES, frames_to_tc, tc_to_frames
from edlelch.timeline import build_timeline, select

R25 = RATES["25"]
T0 = tc_to_frames("10:00:00:00", R25)
tc = lambda f: frames_to_tc(f, R25)


def ev(i, kind, frames, **kw):
    return Event(i, 1, kind, frames, "25", "locked", 0.0, **kw)


def cfg(**kw):
    c = json.loads(json.dumps(DEFAULT_CONFIG))
    c["cameras"] = c["cameras"][:4]
    c.update(kw)
    return c


# ---- Erkennung ---------------------------------------------------------------
def test_clock_reports_a_jump_after_three_frames_not_on_a_single_outlier():
    jumps = []
    clock = MasterClock()
    clock.on_jump = lambda t, old, new, rate: jumps.append((round(old), round(new)))
    for i in range(10):
        clock.observe(100 + i / 25, T0 + i, R25)
    clock.observe(100 + 10 / 25, T0 + 500, R25)                # ein einzelner Ausreißer
    for i in range(11, 20):
        clock.observe(100 + i / 25, T0 + i, R25)
    assert jumps == [] and clock.jumps == 0
    for i in range(20, 26):                                    # ab hier steht der Timecode eine Stunde früher
        clock.observe(100 + i / 25, T0 - 90000 + i, R25)
    assert jumps == [(T0 + 22, T0 - 90000 + 22)] and clock.jumps == 1
    assert clock.read(100 + 30 / 25).frames == T0 - 90000 + 30


def test_jump_in_the_audio_signal_is_found_by_the_real_decoder():
    from test_app import run_reader
    jumps = []
    a = generate(T0, 60, R25, 48000)
    b = generate(T0 + 25 * 600, 60, R25, 48000)                # zehn Minuten später
    import edlelch.clock as clockmod
    original = clockmod.MasterClock.__init__

    def patched(self, *args, **kw):
        original(self, *args, **kw)
        self.on_jump = lambda t, old, new, rate: jumps.append((old, new))

    clockmod.MasterClock.__init__ = patched
    try:
        clock, _, _ = run_reader(np.concatenate([a, b]), 48000)
    finally:
        clockmod.MasterClock.__init__ = original
    assert len(jumps) == 1 and clock.jumps == 1
    old, new = jumps[0]
    # Das zweite Stück beginnt 60 Bilder nach dem ersten und trägt einen um 15000 höheren Timecode
    assert abs(new - old - (25 * 600 - 60)) < 0.6              # Größe des Sprungs
    assert 60 <= old - T0 <= 64                                # erkannt innerhalb von drei, vier Bildern


# ---- Aufnahme ---------------------------------------------------------------
@pytest.fixture
def engine(tmp_path):
    e = Engine(tmp_path, audio=False)
    yield e
    e.shutdown()


def test_jump_during_recording_splits_the_clip_and_raises_an_alarm(engine):
    engine.on_program(2)
    engine.start_recording()
    time.sleep(0.15)
    start = engine.store.events(engine.session_id)[0].frames
    engine.on_tc_jump(time.monotonic(), start + 100.3, start - 5000.6, R25)       # Sprung zurück
    time.sleep(0.1)
    engine.stop_recording()
    kinds = [(e.kind, e.input) for e in engine.store.events(engine.session_id)]
    assert kinds == [("start", 2), ("jumpout", 2), ("jumpin", 2), ("stop", None)]
    d = engine.detail()
    assert len(d["jump_alerts"]) == 1 and d["jump_alerts"][0]["recording"] is True
    assert d["jump_alerts"][0]["from"] == tc(start + 100) and d["jump_alerts"][0]["delta"].startswith("−")
    assert d["jumps"] == 1 and "1 Timecode-Sprung" in d["problems"][0]
    _, tl = engine.timeline()
    assert [(c.input, c.segment, c.rec_in, c.rec_out) for c in tl.clips][0] == (2, 1, start, start + 100)   # nichts verloren
    assert tl.clips[1].segment == 2 and tl.clips[1].rec_in == start - 5001 and tl.clips[1].input == 2
    sprung = [m for m in tl.markers if m.label == "Timecode-Sprung"]
    assert len(sprung) == 1 and f"von {tc(start + 100)}" in sprung[0].note and "Abschnitt 2 beginnt" in sprung[0].note
    engine.dismiss_jumps()
    assert engine.detail()["jump_alerts"] == [] and engine.detail()["jumps"] == 1     # bestätigt, bleibt aber in der Session
    data = engine.store.dump_session(engine.session_id)                             # Session-Datei behält den Sprung
    other = engine.import_session(data)
    assert engine.timeline(other)[1].jumps == 1


def test_jump_without_recording_only_warns(engine):
    engine.on_tc_jump(time.monotonic(), T0 + 10, T0 + 2000, R25)
    assert engine.store.events(engine.session_id) == []
    alert = engine.detail()["jump_alerts"][0]
    assert alert["recording"] is False and alert["delta"] == "+00:01:19:15"
    assert any("TIMECODE-SPRUNG" in line for line in __import__("edlelch.log", fromlist=["tail"]).tail(engine.log_dir, 50))


# ---- Abschnitte und Probleme ---------------------------------------------------
def two_takes(second_start):
    return [ev(1, "start", T0, input=1), ev(2, "cut", T0 + 100, input=2), ev(3, "stop", T0 + 200),
            ev(4, "start", second_start, input=3), ev(5, "marker", second_start + 10, marker=0),
            ev(6, "cut", second_start + 50, input=1), ev(7, "stop", second_start + 150)]


def test_start_and_stop_make_sections_and_a_gap_is_no_problem():
    tl = build_timeline(two_takes(T0 + 5000), cfg())
    assert [(s["number"], s["origin"], s["clips"], s["markers"]) for s in tl.segments] == [(1, "start", 2, 0), (2, "start", 2, 1)]
    assert tl.problems == [] and [c.segment for c in tl.clips] == [1, 1, 2, 2]
    lines = [l for l in export.edl("X", tl).splitlines() if l[:3].isdigit()]
    recs = [l.split()[-2] for l in lines]
    assert recs == sorted(recs)                                # Record-Timecode steigt, mit Lücke


def test_backward_and_repeated_timecode_is_reported():
    back = build_timeline(two_takes(T0 - 9000), cfg())         # zweite Aufnahme mit früherem Timecode
    assert len(back.problems) == 1 and "läuft rückwärts" in back.problems[0]
    twice = build_timeline(two_takes(T0 + 150), cfg())         # derselbe Bereich noch einmal
    assert len(twice.problems) == 1 and "doppelt" in twice.problems[0]
    day = R25.day_frames
    night = build_timeline([ev(1, "start", day - 100, input=1), ev(2, "cut", 50, input=2), ev(3, "stop", 200)], cfg())
    assert [c.duration for c in night.clips] == [150, 150] and "Mitternacht" in night.problems[0]
    assert build_timeline([], cfg()).segments == []


def test_jump_events_in_the_timeline():
    events = [ev(1, "start", T0, input=1), ev(2, "cut", T0 + 100, input=2),
              ev(3, "jumpout", T0 + 180, input=2), ev(4, "jumpin", T0 + 90000, input=2),
              ev(5, "cut", T0 + 90050, input=3), ev(6, "stop", T0 + 90100)]
    tl = build_timeline(events, cfg())
    assert [(c.input, c.segment, c.rec_in - T0, c.rec_out - T0) for c in tl.clips] == [
        (1, 1, 0, 100), (2, 1, 100, 180), (2, 2, 90000, 90050), (3, 2, 90050, 90100)]
    assert tl.jumps == 1 and [s["origin"] for s in tl.segments] == ["start", "jump"] and len(tl.problems) == 1
    tl50 = build_timeline([ev(1, "start", T0, input=1), ev(2, "jumpout", T0 + 10, input=1),
                           ev(3, "jumpin", T0 + 500, input=1), ev(4, "stop", T0 + 600)], cfg(record_fps="50"))
    assert [(c.rec_in, c.rec_out) for c in tl50.clips] == [(2 * T0, 2 * T0 + 20), (2 * T0 + 1000, 2 * T0 + 1200)]
    assert "von 10:00:00:10 auf 10:00:20:00" in tl50.markers[0].note


# ---- Export nach Abschnitt und Bereich ---------------------------------------------
def test_export_of_one_section_or_a_timecode_range():
    events = two_takes(T0 - 9000)
    events.insert(2, ev(9, "mixend", T0 + 112, input=2))       # Blende am Anfang von Clip 2
    c = cfg()
    c["cameras"][1]["offset"] = -2
    tl = build_timeline(events, c)
    assert tl.problems and tl.clips[1].transition == 12
    one = select(tl, segment=1)
    assert [x.index for x in one.clips] == [1, 2] and one.problems == [] and len(one.segments) == 1
    assert select(tl, segment=2).markers[0].index == 1 and select(tl, segment=1).markers == []
    part = select(tl, segment=1, tc_from=tc(T0 + 50), tc_to=tc(T0 + 150))
    assert [(x.rec_in - T0, x.rec_out - T0, x.duration) for x in part.clips] == [(50, 100, 50), (100, 150, 50)]
    assert part.clips[0].src_in == T0 + 50 and part.clips[1].src_in == T0 + 98 and part.clips[1].transition == 12
    head = select(tl, tc_from=tc(T0 + 105))                    # Anfang mitten in der Blende abgeschnitten
    assert (head.clips[0].rec_in - T0, head.clips[0].src_in - T0, head.clips[0].transition) == (105, 103, 0)
    assert [x.segment for x in head.clips] == [1]              # Abschnitt 2 liegt vor dem Bereich
    assert select(tl, tc_to=tc(T0)).clips[-1].segment == 2 and select(tl) is tl
    for bad in (dict(segment=7), dict(tc_from=tc(T0 + 10), tc_to=tc(T0 + 10)), dict(tc_from="quatsch")):
        with pytest.raises(ValueError):
            select(tl, **bad)
    for fmt in export.FORMATS:                                 # jede Auswahl lässt sich in jedem Format schreiben
        assert isinstance(export.render(fmt, "X", part)[1], str)
        assert isinstance(export.render(fmt, "X", part, multicam=True)[1], str)
    assert export.avid_markers("X", part) == ""                # im Bereich liegt kein Marker
    edl = export.edl("X", part)
    assert f"{tc(T0 + 50)} {tc(T0 + 100)} {tc(T0 + 50)} {tc(T0 + 100)}" in edl and " D    012 " in edl


def test_selection_through_engine_and_api(tmp_path):
    engine = Engine(tmp_path, audio=False)
    client = create_app(engine).test_client()
    engine.save_config(engine.config(), "Show")
    for cam in (1, 2):
        engine.on_program(cam)
        engine.start_recording()
        time.sleep(0.2)
        engine.on_program(cam + 2)
        time.sleep(0.2)
        engine.stop_recording()
        time.sleep(0.6)                                        # zweite Aufnahme: Umschalten ist kurz gesperrt
    d = client.get("/api/detail").json
    assert [s["number"] for s in d["segments"]] == [1, 2] and d["problems"] == [] and d["segments"][0]["start_tc"]
    r = client.get("/api/export/edl?segment=2")
    assert "Show%20Abschnitt%202.edl" in r.headers["Content-Disposition"]
    assert "TITLE: Show Abschnitt 2" in r.get_data(as_text=True) and r.get_data(as_text=True).count("\n001 ") == 1
    lo = d["segments"][0]["start_tc"]
    r = client.get(f"/api/export/csv?from={lo}")
    assert f"Show%20{lo.replace(':', '.')}%20bis%20Ende.csv" in r.headers["Content-Disposition"]
    assert client.get("/api/export/edl?segment=9").status_code == 400
    assert client.get("/api/export/edl?from=12:00").status_code == 400
    files = client.post("/api/export-all", json={"segment": "1"}).json["files"]
    assert len(files) == 7 and all("Show Abschnitt 1" in f for f in files)
    assert len(client.post("/api/export-all", json={"multicam": True, "segment": 2}).json["files"]) == 2
    engine.on_tc_jump(time.monotonic(), T0, T0 + 50, R25)
    assert len(client.get("/api/detail").json["jump_alerts"]) == 1
    assert client.post("/api/jumps/dismiss").status_code == 200 and client.get("/api/detail").json["jump_alerts"] == []
    engine.shutdown()
