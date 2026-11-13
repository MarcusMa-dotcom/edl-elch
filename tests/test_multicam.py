"""Multicam-Sequenz als Wahl beim Export: FCP-7-XML (Multiclip) und FCPXML (mc-clip)."""
import json
import time
import xml.etree.ElementTree as ET

from edlelch import export
from edlelch.engine import Engine
from edlelch.server import create_app
from edlelch.store import DEFAULT_CONFIG, Event
from edlelch.timecode import RATES, tc_to_frames
from edlelch.timeline import build_timeline

T0 = tc_to_frames("10:00:00:00", RATES["25"])
DAY = RATES["25"].day_frames


def timeline():
    """Vier Kameras eingerichtet, drei geschnitten. Kamera 2 mit Offset -2, Kamera 3 mit +1, eine Blende auf 3."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["cameras"] = cfg["cameras"][:4]
    cfg["cameras"][1]["offset"] = -2
    cfg["cameras"][2]["offset"] = 1
    cfg["cameras"][2]["clip"] = "CAM3_ISO.mov"

    def ev(i, kind, frames, **kw):
        return Event(i, 1, kind, frames, "25", "locked", 0.0, **kw)

    events = [ev(1, "start", T0, input=1), ev(2, "cut", T0 + 100, input=2), ev(3, "cut", T0 + 250, input=3),
              ev(4, "mixend", T0 + 262, input=3), ev(5, "marker", T0 + 120, marker=0, note="gut"),
              ev(6, "cut", T0 + 400, input=1), ev(7, "stop", T0 + 500)]
    return build_timeline(events, cfg)


def test_angles_are_all_cameras_of_the_session():
    tl = timeline()
    assert [(a["input"], a["offset"]) for a in export.angles(tl)] == [(1, 0), (2, -2), (3, 1), (4, 0)]
    tl.cameras = []                                   # ohne Einrichtung: wenigstens die geschnittenen Kameras
    assert [a["input"] for a in export.angles(tl)] == [1, 2, 3]


def test_fcp7_multiclip_carries_the_active_camera_per_cut():
    tl = timeline()
    filename, text = export.render("fcp7xml", "Show", tl, multicam=True)
    assert filename == "Show_Multicam.xml"
    seq = ET.fromstring(text.split("<!DOCTYPE xmeml>")[1]).find("sequence")
    assert seq.findtext("name") == "Show Multicam" and seq.findtext("timecode/string") == "10:00:00:00"
    track = seq.find("media/video/track")
    items = track.findall("clipitem")
    assert len(items) == 4 and len(track.findall("transitionitem")) == 1
    active = []
    for item, clip in zip(items, tl.clips):
        mc = item.find("multiclip")
        ang = mc.findall("track/angle")
        assert len(ang) == 4 and mc.findtext("synctype") == "1" and mc.findtext("collapsed") == "FALSE"
        on = [a.findtext("clip/name") for a in ang if a.findtext("activevideoangle") == "TRUE"]
        assert len(on) == 1
        active.append(on[0])
        # Vorlauf 2 (kleinster Offset -2): Zeit im Multiclip = Timecode des Programms - 2
        assert int(item.findtext("in")) == clip.rec_in - 2
        # Premiere richtet die Winkel am Medienanfang aus: im Winkel selbst keine Verschiebung
        assert [int(a.findtext("clip/in")) for a in ang] == [0, 0, 0, 0]
        inner = [a.find("clip/media/video/track/clipitem") for a in ang]
        assert all((x.findtext("in"), x.findtext("start")) == ("0", "0") and x.find("file") is not None for x in inner)
    assert active == ["Kamera 1", "Kamera 2", "Kamera 3", "Kamera 1"]
    assert [(i.findtext("start"), i.findtext("end")) for i in items] == [("0", "100"), ("100", "-1"), ("-1", "400"), ("400", "500")]
    assert int(items[1].findtext("out")) - int(items[1].findtext("in")) == 150 + 12      # Blendfleisch
    files = [f for f in seq.iter("file") if f.find("name") is not None]
    assert sorted(f.get("id") for f in files) == ["file-1", "file-2", "file-3", "file-4"]    # jede Datei einmal beschrieben
    assert {f.get("id"): f.findtext("timecode/reel/name") for f in files}["file-3"] == "CAM3"
    # der Offset jeder Kamera steckt im Timecode-Anfang ihrer Quelle: Vorlauf + Offset
    start_tc = {f.get("id"): (f.findtext("timecode/frame"), f.findtext("timecode/string")) for f in files}
    assert start_tc == {"file-1": ("2", "00:00:00:02"), "file-2": ("0", "00:00:00:00"),
                        "file-3": ("3", "00:00:00:03"), "file-4": ("2", "00:00:00:02")}
    # Gegenprobe wie Premiere: Zeit m im Multiclip zeigt Timecode Anfang + m, verlangt ist Programm-Timecode + Offset
    offsets = {"Kamera 1": 0, "Kamera 2": -2, "Kamera 3": 1}
    for item, clip, name in zip(items, tl.clips, active):
        fid = "file-" + name[-1]
        assert int(start_tc[fid][0]) + int(item.findtext("in")) == clip.rec_in + offsets[name] == clip.src_in
    assert seq.find("marker").findtext("in") == "120"
    ids = [e.get("id") for e in seq.iter() if e.get("id") and e.tag != "file"]
    assert len(ids) == len(set(ids))                                  # Kennungen eindeutig


def test_fcpxml_multicam_clip():
    tl = timeline()
    filename, text = export.render("fcpxml", "Show", tl, multicam=True)
    assert filename == "Show_Multicam.fcpxml"
    root = ET.fromstring(text.split("<!DOCTYPE fcpxml>")[1])
    res = root.find("resources")
    assets = {a.get("id"): a.get("name") for a in res.findall("asset")}
    assert sorted(assets.values()) == ["CAM3_ISO.mov", "Kamera 1", "Kamera 2", "Kamera 4"]
    media = res.find("media")
    ang = {a.get("angleID"): a.find("asset-clip") for a in media.findall("multicam/mc-angle")}
    assert sorted(ang) == ["cam1", "cam2", "cam3", "cam4"]
    assert (ang["cam1"].get("offset"), ang["cam1"].get("start")) == ("0/25s", "0/25s")
    assert (ang["cam2"].get("offset"), ang["cam2"].get("start")) == ("2/25s", "0/25s")       # Offset -2: Winkel beginnt später
    assert (ang["cam3"].get("offset"), ang["cam3"].get("start")) == ("0/25s", "1/25s")       # Offset +1: Winkel beginnt im Clip
    assert ang["cam2"].get("duration") == f"{DAY - 2}/25s"
    ids = [e.get("id") for e in res]
    assert len(ids) == len(set(ids)) and res.find("effect").get("id") != media.get("id")
    spine = root.find("library/event/project/sequence/spine")
    clips = spine.findall("mc-clip")
    assert [c.find("mc-source").get("angleID") for c in clips] == ["cam1", "cam2", "cam3", "cam1"]
    assert all(c.get("ref") == media.get("id") and c.find("mc-source").get("srcEnable") == "all" for c in clips)
    assert clips[0].get("start") == f"{T0}/25s" and clips[0].get("offset") == f"{T0}/25s"
    assert clips[2].get("start") == f"{T0 + 250 + 6}/25s"            # Schnittkante in der Mitte der Blende
    assert len(spine.findall("transition")) == 1 and spine.find("asset-clip") is None
    assert clips[1].find("marker").get("start") == f"{T0 + 120}/25s"
    total = sum(int(c.get("duration").split("/")[0]) for c in clips)
    assert total == 500


def test_normal_export_is_unchanged_and_lists_ignore_the_choice():
    tl = timeline()
    for fmt in export.FORMATS:
        plain = export.render(fmt, "Show", tl)
        if fmt in export.MULTICAM_FORMATS:
            assert export.render(fmt, "Show", tl, multicam=True) != plain
            assert "multiclip" not in plain[1] and "mc-clip" not in plain[1]
        else:
            assert export.render(fmt, "Show", tl, multicam=True) == plain


def test_choice_at_export_through_engine_and_api(tmp_path):
    engine = Engine(tmp_path, audio=False)
    client = create_app(engine).test_client()
    engine.on_program(1)
    engine.start_recording()
    time.sleep(0.15)
    engine.on_program(3)
    time.sleep(0.15)
    engine.stop_recording()
    name = engine.store.session(engine.session_id)["name"]
    r = client.get("/api/export/fcp7xml?multicam=1")
    assert f"{name}_Multicam.xml".replace(" ", "%20") in r.headers["Content-Disposition"]
    assert r.get_data(as_text=True).count("<multiclip ") == 2 and r.get_data(as_text=True).count("<angle>") == 16
    assert "<multiclip" not in client.get("/api/export/fcp7xml").get_data(as_text=True)
    assert "mc-clip" in client.get("/api/export/fcpxml?multicam=1").get_data(as_text=True)
    assert "_Multicam" not in client.get("/api/export/edl?multicam=1").headers["Content-Disposition"]
    files = client.post("/api/export-all", json={"multicam": True}).json["files"]
    assert sorted(f.split("/")[-1].replace(name, "X") for f in files) == ["X_Multicam.fcpxml", "X_Multicam.xml"]
    assert len(client.post("/api/export-all", json={}).json["files"]) == 7      # normale Sequenz: alle Formate
    assert any(f["multicam"] for f in client.get("/api/detail").json["formats"])
    engine.shutdown()
