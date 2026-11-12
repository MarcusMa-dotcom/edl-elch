import time
import xml.etree.ElementTree as ET

import numpy as np
import pytest

from edlelch import export
from edlelch.clock import FREEWHEEL, LOCKED, SYSTEM, MasterClock
from edlelch.ltc.decoder import LTCDecoder
from edlelch.ltc.generator import generate
from edlelch.store import DEFAULT_CONFIG, Event
from edlelch.timecode import RATES, frames_to_tc, parts_to_frames, rate_from_measurement, tc_to_frames
from edlelch.timeline import build_timeline

R25 = RATES["25"]


# ---- Timecode ----------------------------------------------------------------
@pytest.mark.parametrize("key", list(RATES))
def test_timecode_roundtrip(key):
    rate = RATES[key]
    for frames in [0, 1, rate.base - 1, rate.base, 1799, 1800, 17981, 17982, 17983, 107892,
                   rate.day_frames - 1, 123456, 2000000]:
        frames %= rate.day_frames
        assert tc_to_frames(frames_to_tc(frames, rate), rate) == frames


def test_drop_frame_known_values():
    df = RATES["29.97df"]
    assert frames_to_tc(1800, df) == "00:01:00;02"      # 00:01:00;00 und ;01 fallen aus
    assert frames_to_tc(1799, df) == "00:00:59;29"
    assert frames_to_tc(17982, df) == "00:10:00;00"      # jede zehnte Minute ohne Auslassung
    assert tc_to_frames("01:00:00;00", df) == 107892
    assert frames_to_tc(df.day_frames, df) == "00:00:00;00"


def test_rate_detection():
    assert rate_from_measurement(25.0003, False).key == "25"
    assert rate_from_measurement(29.97, True).key == "29.97df"
    assert rate_from_measurement(29.971, False).key == "29.97"
    assert rate_from_measurement(30.0005, False).key == "30"
    assert rate_from_measurement(23.9765, False).key == "23.976"
    assert rate_from_measurement(24.0, False).key == "24"


# ---- LTC-Decoder ---------------------------------------------------------------
def decode_all(signal, sr, block=480):
    dec = LTCDecoder(sr)
    out = []
    for i in range(0, len(signal), block):
        out += dec.feed(signal[i:i + block])
    return out


@pytest.mark.parametrize("key,sr", [("25", 48000), ("25", 44100), ("24", 48000), ("23.976", 48000),
                                    ("29.97df", 48000), ("30", 96000), ("29.97", 44100)])
def test_decoder_reads_generated_ltc(key, sr):
    rate = RATES[key]
    start = tc_to_frames("09:59:58:20", rate)
    sig = generate(start, 100, rate, sr)
    frames = decode_all(sig, sr)
    assert len(frames) >= 98                       # höchstens der Anfang fehlt
    numbers = [parts_to_frames(f.hours, f.minutes, f.seconds, f.frames, rate) for f in frames]
    assert numbers == list(range(numbers[0], numbers[0] + len(numbers)))
    assert numbers[-1] == start + 98        # dem letzten Frame fehlt im Testsignal die Schlussflanke
    assert all(f.drop_frame == rate.drop for f in frames)
    # Frame-Ende sitzt auf gut ein Sample genau (Rechtecksignal), daraus folgt die Bildrate
    expected_len = sr / rate.fps
    for f in frames[1:]:
        assert abs(f.length_samples - expected_len) < 1.6
    last = frames[-1]
    assert abs(last.end_sample - 99 * expected_len) < 1.5
    assert rate_from_measurement(sr / np.median([f.length_samples for f in frames[1:]]), last.drop_frame) == rate


def test_decoder_survives_noise_level_and_polarity():
    rng = np.random.default_rng(1)
    sig = generate(tc_to_frames("23:59:59:00", R25), 60, R25, 48000, amplitude=0.05)
    sig = -sig + rng.normal(0, 0.004, len(sig)).astype(np.float32)   # leise, verrauscht, invertiert
    # Tiefpass wie eine reale Leitung: Flanken werden rund
    sig = np.convolve(sig, np.ones(4) / 4, mode="same").astype(np.float32)
    frames = decode_all(sig, 48000, block=256)
    texts = [f.text for f in frames]
    assert "23:59:59:24" in texts and "00:00:00:00" in texts and "00:00:01:08" in texts
    assert len(frames) >= 58


def test_decoder_ignores_silence_and_noise():
    rng = np.random.default_rng(2)
    assert decode_all(np.zeros(48000, dtype=np.float32), 48000) == []
    assert decode_all(rng.normal(0, 0.2, 96000).astype(np.float32), 48000) == []


def test_decoder_recovers_after_dropout():
    a = generate(tc_to_frames("01:00:00:00", R25), 30, R25)
    gap = np.zeros(5000, dtype=np.float32)
    b = generate(tc_to_frames("02:00:00:00", R25), 30, R25)
    frames = decode_all(np.concatenate([a, gap, b]), 48000)
    texts = [f.text for f in frames]
    assert "01:00:01:03" in texts and "02:00:01:03" in texts


# ---- Master-Clock --------------------------------------------------------------
def test_clock_lock_freewheel_and_jump():
    clock = MasterClock()
    assert clock.read().state == SYSTEM
    t0 = time.monotonic() - 2.0
    base = tc_to_frames("10:00:00:00", R25)
    rng = np.random.default_rng(3)
    for n in range(50):                      # zwei Sekunden LTC mit 3 ms Zeitrauschen
        clock.observe(t0 + n / 25 + rng.normal(0, 0.003), base + n, R25)
    r = clock.read(t0 + 49 / 25 + 0.02)      # mitten in Frame 49
    assert r.state == LOCKED
    assert r.frames == base + 49
    # Ereignis in der Vergangenheit wird auf den richtigen Frame gelegt
    assert clock.read(t0 + 10 / 25 + 0.02).frames == base + 10
    # ein einzelner Ausreißer verstellt die Uhr nicht
    clock.observe(t0 + 50 / 25, base + 5000, R25)
    assert clock.read(t0 + 50 / 25 + 0.02).frames == base + 50
    # drei abweichende Frames in Folge: neuer Timecode wird übernommen
    for n in range(51, 56):
        clock.observe(t0 + n / 25, base + 9000 + n, R25)
    assert clock.read(t0 + 55 / 25 + 0.02).frames == base + 9000 + 55
    time.sleep(0.6)                          # LTC bleibt aus
    assert clock.read().state == FREEWHEEL


# ---- Timeline und Offsets ------------------------------------------------------
def ev(i, kind, tc, input=None, marker=None, note=""):
    return Event(i, 1, kind, tc_to_frames(tc, R25), "25", "locked", 0.0, input, marker, note)


def sample_timeline(global_offset=0, cam2_offset=0):
    cfg = {**DEFAULT_CONFIG, "global_offset": global_offset,
           "cameras": [dict(c) for c in DEFAULT_CONFIG["cameras"]]}
    cfg["cameras"][1]["offset"] = cam2_offset
    events = [
        ev(1, "start", "10:00:00:00", input=1),
        ev(2, "cut", "10:00:04:10", input=2),
        ev(3, "marker", "10:00:05:00", marker=0, note="Solo"),
        ev(4, "cut", "10:00:08:00", input=3),
        ev(5, "cut", "10:00:08:00", input=1),      # gleicher Frame: Kamera 3 entfällt
        ev(6, "stop", "10:00:12:00"),
        ev(7, "start", "10:05:00:00", input=2),
        ev(8, "stop", "10:05:02:00"),
    ]
    return build_timeline(events, cfg)


def test_timeline_cuts_are_contiguous():
    tl = sample_timeline()
    assert [(c.input, tl.tc(c.rec_in), tl.tc(c.rec_out)) for c in tl.clips] == [
        (1, "10:00:00:00", "10:00:04:10"), (2, "10:00:04:10", "10:00:08:00"),
        (1, "10:00:08:00", "10:00:12:00"), (2, "10:05:00:00", "10:05:02:00")]
    assert tl.markers[0].label == "Sehr gut" and tl.tc(tl.markers[0].frames) == "10:00:05:00"


def test_camera_offset_shifts_source_only():
    tl = sample_timeline(cam2_offset=-2)
    c1, c2 = tl.clips[0], tl.clips[1]
    assert (tl.tc(c2.rec_in), tl.tc(c2.rec_out)) == ("10:00:04:10", "10:00:08:00")
    assert (tl.tc(c2.src_in), tl.tc(c2.src_out)) == ("10:00:04:08", "10:00:07:23")
    assert c1.src_in == c1.rec_in and c2.duration == 90


def test_global_offset_moves_cuts_not_start_stop():
    tl = sample_timeline(global_offset=3)
    assert [(tl.tc(c.rec_in), tl.tc(c.rec_out)) for c in tl.clips[:3]] == [
        ("10:00:00:00", "10:00:04:13"), ("10:00:04:13", "10:00:08:03"), ("10:00:08:03", "10:00:12:00")]


def test_open_clip_runs_until_now():
    events = [ev(1, "start", "10:00:00:00", input=1), ev(2, "cut", "10:00:02:00", input=2)]
    tl = build_timeline(events, DEFAULT_CONFIG, now_frames=tc_to_frames("10:00:03:00", R25))
    assert tl.clips[-1].open and tl.clips[-1].duration == 25


# ---- Blenden und DVE -----------------------------------------------------------
def mix_timeline(mix="10:00:04:22", cam2_offset=0, **cfg_extra):
    cfg = {**DEFAULT_CONFIG, **cfg_extra, "cameras": [dict(c) for c in DEFAULT_CONFIG["cameras"]]}
    cfg["cameras"][1]["offset"] = cam2_offset
    events = [
        ev(1, "start", "10:00:00:00", input=1),
        ev(2, "cut", "10:00:04:10", input=2),
        ev(3, "mixend", mix, input=2),               # Kamera 1 erlischt: Blende fertig
        ev(4, "marker", "10:00:04:15", marker=3),
        ev(5, "cut", "10:00:08:00", input=3),
        ev(6, "dve", "10:00:09:00", note="Kameras 1, 3, 4"),
        ev(7, "dveend", "10:00:10:05"),
        ev(8, "cut", "10:00:12:00", input=1),
        ev(9, "mixend", "10:00:12:00", input=1),     # gleichzeitig: harter Schnitt
        ev(10, "stop", "10:00:14:00"),
    ]
    return build_timeline(events, cfg)


def test_two_red_cameras_become_a_dissolve():
    tl = mix_timeline()
    assert [c.transition for c in tl.clips] == [0, 12, 0, 0]
    a, b = tl.clips[0], tl.clips[1]
    assert a.rec_out == b.rec_in == tc_to_frames("10:00:04:10", R25)     # Blende beginnt am Schnitt
    assert tl.incoming(1) == 12 and tl.outgoing(0) == 12 and tl.outgoing(1) == 0


def test_dissolve_thresholds():
    assert [c.transition for c in mix_timeline(mix="10:00:04:11").clips] == [0, 0, 0, 0]       # 1 Bild: Schnitt
    assert [c.transition for c in mix_timeline(mix_min_frames=1, mix="10:00:04:11").clips][1] == 1
    long = mix_timeline(mix="10:00:07:10", mix_max_seconds=2)                                # 3 s, Grenze 2 s
    assert [c.transition for c in long.clips] == [0, 0, 0, 0]
    hint = [m for m in long.markers if m.label == "Zwei Kameras rot"][0]
    assert hint.duration == 75 and hint.type == -1
    assert [c.transition for c in mix_timeline(mix="10:00:07:10", mix_max_seconds=0).clips][1] == 75


def test_dve_is_a_marker_not_a_cut():
    tl = mix_timeline()
    dve = [m for m in tl.markers if m.label == "DVE"][0]
    assert tl.tc(dve.frames) == "10:00:09:00" and dve.duration == 30 and "Kameras 1, 3, 4" in dve.note
    assert [c.input for c in tl.clips] == [1, 2, 3, 1]


def test_edl_dissolve_lines():
    lines = export.render("edl", "Mix", mix_timeline(cam2_offset=-2))[1].split("\r\n")
    assert "002  CAM1     V     C        10:00:04:10 10:00:04:10 10:00:04:10 10:00:04:10" in lines
    assert "002  CAM2     V     D    012 10:00:04:08 10:00:07:23 10:00:04:10 10:00:08:00" in lines
    i = lines.index("002  CAM2     V     D    012 10:00:04:08 10:00:07:23 10:00:04:10 10:00:08:00")
    assert lines[i + 1:i + 4] == ["* FROM CLIP NAME: Kamera 1", "* TO CLIP NAME: Kamera 2", "* EDL-ELCH OFFSET: -2 FRAMES"]
    assert "001  CAM1     V     C        10:00:00:00 10:00:04:10 10:00:00:00 10:00:04:10" in lines


def test_fcp7xml_dissolve():
    root = ET.fromstring(export.render("fcp7xml", "Mix", mix_timeline(cam2_offset=-2))[1].split("<!DOCTYPE xmeml>")[1])
    track = root.find(".//track")
    assert [e.tag for e in track][:4] == ["clipitem", "transitionitem", "clipitem", "clipitem"]
    a, tr, b = track[0], track[1], track[2]
    assert (tr.findtext("start"), tr.findtext("end"), tr.findtext("alignment")) == ("110", "122", "start")
    assert tr.findtext("effect/name") == "Cross Dissolve"
    assert (a.findtext("start"), a.findtext("end"), a.findtext("in"), a.findtext("out")) == ("0", "-1", "900000", "900122")
    assert (b.findtext("start"), b.findtext("end"), b.findtext("in"), b.findtext("out")) == ("-1", "200", "900108", "900198")
    dve = [m for m in root.findall("sequence/marker") if m.findtext("name") == "DVE"][0]
    assert (dve.findtext("in"), dve.findtext("out")) == ("225", "255")


def test_fcpxml_dissolve_is_centred_and_gapless():
    root = ET.fromstring(export.render("fcpxml", "Mix", mix_timeline(cam2_offset=-2))[1].split("<!DOCTYPE fcpxml>")[1])
    spine = root.find(".//spine")
    assert [e.tag for e in spine] == ["asset-clip", "transition", "asset-clip", "asset-clip", "asset-clip"]
    a, tr, b = spine[0], spine[1], spine[2]
    assert (a.get("offset"), a.get("duration")) == ("900000/25s", "116/25s")
    assert (tr.get("offset"), tr.get("duration")) == ("900110/25s", "12/25s")
    assert (b.get("offset"), b.get("start"), b.get("duration")) == ("900116/25s", "900114/25s", "84/25s")
    effect = root.find("resources/effect")
    assert tr.find("filter-video").get("ref") == effect.get("id")
    clips = [e for e in spine if e.tag == "asset-clip"]
    assert sum(int(e.get("duration").split("/")[0]) for e in clips) == 350
    # Marker bei 10:00:04:15 liegt vor der verschobenen Kante, also noch im ersten Clip
    assert a.find("marker").get("start") == "900115/25s"


# ---- Exporte -------------------------------------------------------------------
def test_edl():
    name, text = export.render("edl", "Test Show", sample_timeline(cam2_offset=-2))
    assert name == "Test Show.edl"
    lines = text.split("\r\n")
    assert lines[0] == "TITLE: Test Show" and lines[1] == "FCM: NON-DROP FRAME"
    assert "001  CAM1     V     C        10:00:00:00 10:00:04:10 10:00:00:00 10:00:04:10" in lines
    assert "002  CAM2     V     C        10:00:04:08 10:00:07:23 10:00:04:10 10:00:08:00" in lines
    assert "* EDL-ELCH OFFSET: -2 FRAMES" in lines


def test_fcp7xml_is_wellformed_and_consistent():
    _, text = export.render("fcp7xml", "Test", sample_timeline(cam2_offset=-2))
    root = ET.fromstring(text.split("<!DOCTYPE xmeml>")[1])
    items = root.findall(".//clipitem")
    assert len(items) == 4
    second = items[1]
    assert (second.findtext("start"), second.findtext("end")) == ("110", "200")
    assert second.findtext("in") == str(tc_to_frames("10:00:04:08", R25))
    assert int(second.findtext("out")) - int(second.findtext("in")) == 90
    assert root.findtext("sequence/timecode/string") == "10:00:00:00"
    assert root.findtext("sequence/marker/in") == "125"
    assert len(root.findall(".//file/timecode")) == 2      # je Kamera einmal ausgeschrieben


def test_fcpxml_is_wellformed_and_fills_gaps():
    _, text = export.render("fcpxml", "Test", sample_timeline())
    root = ET.fromstring(text.split("<!DOCTYPE fcpxml>")[1])
    spine = root.find(".//spine")
    assert [e.tag for e in spine] == ["asset-clip", "asset-clip", "asset-clip", "gap", "asset-clip"]
    assert spine[0].get("offset") == "900000/25s" and spine[0].get("start") == "900000/25s"
    assert spine[3].get("duration") == f"{(300 - 12) * 25}/25s"
    assert spine[1].find("marker").get("value") == "Sehr gut"
    total = sum(int(e.get("duration").split("/")[0]) for e in spine if e.tag != "transition")
    assert f"{total}/25s" == root.find(".//sequence").get("duration")


def test_other_exports():
    tl = sample_timeline(cam2_offset=-2)
    _, ale = export.render("ale", "Test", tl)
    assert "FPS\t25" in ale and "Kamera 2\tCAM2\t09:59:59:23\t10:05:01:23\tV" in ale
    _, avid = export.render("avid_markers", "Test", tl)
    assert avid == "EDL-Elch\t10:00:05:00\tV1\tgreen\tSehr gut: Solo\t1\r\n"
    _, res = export.render("resolve_markers", "Test", tl)
    assert "|C:ResolveColorGreen |M:Sehr gut: Solo |D:1" in res
    _, table = export.render("csv", "Test", tl)
    assert table.count("\r\n") == 1 + 4 + 1
