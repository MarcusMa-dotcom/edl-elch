"""Bis zu 99 Kameras, Tally-Nummer je Kamera, Rückfall auf den Programm-Feed."""
import json
import time
import xml.etree.ElementTree as ET

import pytest

from edlelch import export
from edlelch.engine import Engine
from edlelch.server import create_app
from edlelch.sources import AtemSource, GpioSource, TslSource
from edlelch.store import DEFAULT_CONFIG, PROGRAM_INPUT, Event, Store
from edlelch.timecode import RATES, tc_to_frames
from edlelch.timeline import build_timeline

T0 = tc_to_frames("10:00:00:00", RATES["25"])


def tally_source(cls=TslSource, cameras=None, fallback=False):
    """Quelle ohne Netzwerk. Sammlungen und Rückfall werden sofort gewertet."""
    log = []
    src = cls({}, lambda i, t: log.append(("cut", i, t)),
              lambda kind, t, input_id=None, note="": log.append((kind, input_id, t)))
    src.window = None
    src.fallback_delay = None
    if cameras is not None:
        src.cameras = lambda: cameras
    src.fallback = lambda: fallback

    def step(t, **tally):               # step(1.0, t5=True, t1=False): Tally-Nummern 5 und 1
        for name, on in tally.items():
            src.set_tally(int(name[1:]), on, t)
        src.flush()
    return src, log, step


@pytest.fixture
def engine(tmp_path):
    e = Engine(tmp_path, audio=False)
    yield e
    e.shutdown()


def cams(n, **changes):
    out = [{"input": i, "tally": i, "name": f"Kamera {i}", "reel": f"CAM{i}", "clip": "", "offset": 0}
           for i in range(1, n + 1)]
    for number, fields in changes.items():
        out[int(number[1:]) - 1].update(fields)
    return out


# ---- Anzahl der Kameras ------------------------------------------------------
def test_up_to_99_cameras(engine):
    cfg = engine.config()
    assert len(cfg["cameras"]) == 8 and all(c["tally"] == c["input"] for c in cfg["cameras"])
    cfg["cameras"] = cams(99)
    engine.save_config(cfg)
    saved = engine.config()["cameras"]
    assert len(saved) == 99 and saved[-1] == {"input": 99, "tally": 99, "name": "Kamera 99", "reel": "CAM99",
                                               "clip": "", "offset": 0}
    engine.on_program(99)
    engine.start_recording()
    time.sleep(0.12)
    engine.on_program(57)
    time.sleep(0.12)
    engine.stop_recording()
    tl = engine.timeline()[1]
    assert [(c.input, c.name, c.reel) for c in tl.clips] == [(99, "Kamera 99", "CAM99"), (57, "Kamera 57", "CAM57")]
    assert len(export.angles(tl)) == 99
    assert export.render("fcp7xml", "X", tl, multicam=True)[1].count("<angle>") == 2 * 99


def test_camera_numbers_are_checked(engine):
    cfg = engine.config()
    cfg["cameras"] = cams(3) + [{"input": 2, "name": "doppelt"}, {"input": 0, "name": "null"},
                                {"input": 100, "name": "zu hoch"}, {"input": "x"}, {"input": 7, "name": ""}]
    engine.save_config(cfg)
    assert [(c["input"], c["tally"], c["name"], c["reel"]) for c in engine.config()["cameras"]] == [
        (1, 1, "Kamera 1", "CAM1"), (2, 2, "Kamera 2", "CAM2"), (3, 3, "Kamera 3", "CAM3"), (7, 7, "Kamera 7", "CAM7")]
    cfg["cameras"] = cams(100)
    engine.save_config(cfg)                                # Nummer 100 fällt weg
    assert len(engine.config()["cameras"]) == 99
    for bad in ([], cams(3, k2={"tally": 1}), cams(2, k1={"tally": -1})):      # keine Kamera, Tally doppelt, Tally negativ
        cfg["cameras"] = bad
        with pytest.raises(ValueError):
            engine.save_config(cfg)
    assert len(engine.config()["cameras"]) == 99           # abgelehnte Einrichtung ändert nichts


def test_older_sessions_get_tally_and_program_defaults(tmp_path):
    s = Store(tmp_path / "edlelch.sqlite")
    sid = s.create_session("Alt")
    s._db.execute("UPDATE sessions SET config=? WHERE id=?", (json.dumps(
        {"cameras": [{"input": 4, "name": "Totale", "reel": "A", "clip": "", "offset": -1}]}), sid))
    cfg = s.session(sid)["config"]
    assert cfg["cameras"] == [{"input": 4, "name": "Totale", "reel": "A", "clip": "", "offset": -1, "tally": 4}]
    assert cfg["program"] == {"enabled": False, "name": "Programm", "reel": "PGM", "clip": "", "offset": 0}
    s.close()


# ---- Tally-Nummer je Kamera -------------------------------------------------
def test_tally_numbers_map_to_cameras_and_others_are_ignored():
    src, log, step = tally_source(cameras={1: 1, 5: 2, 12: 3})
    step(1.0, t1=True)
    step(2.0, t5=True, t1=False)                           # Mischer-Eingang 5 ist Kamera 2
    step(3.0, t7=True)                                     # Eingang 7 gehört zu keiner Kamera: zählt nicht als zweites Rotlicht
    step(4.0, t12=True, t5=False)
    step(5.0, t7=False, t9=True)
    assert [(k, i) for k, i, _ in log] == [("cut", 1), ("cut", 2), ("cut", 3)]
    notes = [n["text"] for n in src.trace if "keiner eingerichteten Kamera" in n["text"]]
    assert len(notes) == 2 and "Tally-Nummer 7" in notes[0]            # je Nummer einmal gemeldet


def test_program_display_of_the_mixer_does_not_fake_a_dissolve():
    """Ein immer rotes Programm-UMD des Mischers darf harte Schnitte nicht zu Blenden machen."""
    src, log, step = tally_source(cameras={1: 1, 2: 2})
    step(0.5, t20=True)                                    # Anzeige „PGM“ ist dauernd rot
    step(1.0, t1=True)
    step(2.0, t2=True, t1=False)
    assert [(k, i) for k, i, _ in log] == [("cut", 1), ("cut", 2)]


def test_contacts_and_atem_use_the_same_table():
    src, log, _ = tally_source(GpioSource, cameras={3: 1, 1: 2})
    src.handle_line("T 0010", 1.0)                         # Kontakt 3 ist Kamera 1
    src.flush()
    src.handle_line("T 1000", 2.0)
    src.flush()
    assert [(k, i) for k, i, _ in log] == [("cut", 1), ("cut", 2)]
    got = []
    atem = AtemSource({}, lambda i, t: got.append(i))
    atem.cameras = lambda: {4: 1, 6: 2}
    for source_id in (4, 6, 3010, 4):                      # 3010: Media Player, keine Kamera
        atem.program_source(source_id, 0.0)
    assert got == [1, 2, 1]
    atem.fallback = lambda: True
    atem.program_source(3010, 0.0)
    assert got[-1] == PROGRAM_INPUT


# ---- Rückfall auf das Programm ----------------------------------------------
def test_without_fallback_the_last_camera_stays():
    _, log, step = tally_source()
    step(1.0, t1=True)
    step(2.0, t1=False)
    step(3.0, t2=True)
    assert [(k, i) for k, i, _ in log] == [("cut", 1), ("cut", 2)]


def test_fallback_cuts_to_program_when_no_camera_is_red():
    _, log, step = tally_source(fallback=True)
    step(1.0, t1=True)
    step(2.0, t1=False)                                    # Einspieler: keine Kamera rot
    step(2.5, t9=False)                                    # Wiederholung ohne Änderung
    step(3.0, t2=True)
    step(4.0, t3=True)                                     # Blende 2 -> 3
    step(4.4, t2=False)
    step(5.0, t1=True, t2=True)                            # DVE
    step(6.0, t1=False, t2=False, t3=False)                # DVE endet im Schwarzen
    assert [(k, i, t) for k, i, t in log] == [
        ("cut", 1, 1.0), ("cut", PROGRAM_INPUT, 2.0), ("cut", 2, 3.0), ("cut", 3, 4.0), ("mixend", 3, 4.4),
        ("dve", None, 5.0), ("dveend", None, 6.0), ("cut", PROGRAM_INPUT, 6.0)]


def test_fallback_waits_a_moment_so_a_hard_cut_is_not_split():
    log = []
    src = TslSource({}, lambda i, t: log.append((i, round(t, 3))))
    src.fallback = lambda: True
    src.window, src.fallback_delay = 0.01, 0.08
    src.set_tally(1, True, 1.0)
    time.sleep(0.05)
    src.set_tally(1, False, 2.0)                           # alte Kamera aus …
    time.sleep(0.04)
    src.set_tally(2, True, 2.04)                           # … neue erst 40 ms später an
    time.sleep(0.2)
    assert log == [(1, 1.0), (2, 2.04)]                    # kein Zwischenclip auf dem Programm
    src.set_tally(2, False, 3.0)
    time.sleep(0.2)
    assert log[-1] == (PROGRAM_INPUT, 3.0)                 # gestempelt, als die Kamera erlosch


def test_program_feed_in_timeline_and_exports():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["cameras"] = cfg["cameras"][:2]
    cfg["program"] = {"enabled": True, "name": "Sendebild", "reel": "PGM", "clip": "PGM_0001.mov", "offset": 3}

    def ev(i, kind, frames, **kw):
        return Event(i, 1, kind, frames, "25", "locked", 0.0, **kw)

    tl = build_timeline([ev(1, "start", T0, input=1), ev(2, "cut", T0 + 100, input=PROGRAM_INPUT),
                         ev(3, "cut", T0 + 200, input=2), ev(4, "stop", T0 + 300)], cfg)
    pgm = tl.clips[1]
    assert (pgm.name, pgm.reel, pgm.clip, pgm.offset, pgm.src_in) == ("Sendebild", "PGM", "PGM_0001.mov", 3, T0 + 103)
    assert "PGM      V     C        10:00:04:03" in export.edl("X", tl)
    assert [a["input"] for a in export.angles(tl)] == [1, 2, PROGRAM_INPUT]            # Programm als letzter Winkel
    seq = ET.fromstring(export.fcp7xml_multicam("X", tl).split("<!DOCTYPE xmeml>")[1]).find("sequence")
    item = seq.findall("media/video/track/clipitem")[1]
    active = [a.findtext("clip/name") for a in item.findall("multiclip/track/angle") if a.findtext("activevideoangle")]
    assert active == ["Sendebild"] and len(item.findall("multiclip/track/angle")) == 3
    fx = ET.fromstring(export.fcpxml_multicam("X", tl).split("<!DOCTYPE fcpxml>")[1])
    assert [a.get("angleID") for a in fx.iter("mc-angle")] == ["cam1", "cam2", "cam0"]
    assert [c.find("mc-source").get("angleID") for c in fx.iter("mc-clip")] == ["cam1", "cam0", "cam2"]
    cfg["program"]["enabled"] = False                      # abgeschaltet: geloggte Schnitte bleiben lesbar
    assert build_timeline([ev(1, "start", T0, input=PROGRAM_INPUT), ev(2, "stop", T0 + 50)], cfg).clips[0].name == "Sendebild"


def test_engine_with_contacts_tally_table_and_fallback(tmp_path):
    engine = Engine(tmp_path, audio=False)
    client = create_app(engine).test_client()
    cfg = engine.config()
    cfg["cameras"] = cams(3, k1={"tally": 4}, k2={"tally": 2}, k3={"tally": 1})
    cfg["program"] = {"enabled": True, "name": "Programm", "reel": "PGM", "clip": "", "offset": 0}
    assert client.put("/api/config", json={"config": cfg}).status_code == 200
    engine.save_settings({"source": {"type": "gpio", "gpio_port": "/dev/gibt-es-nicht"}})
    engine.source.fallback_delay = None
    assert engine.state()["program"] is None
    engine.start_recording()                               # noch kein Rotlicht: Aufnahme beginnt auf dem Programm
    time.sleep(0.15)
    engine.source.handle_line("T 0001", time.monotonic())  # Kontakt 4 ist Kamera 1
    time.sleep(0.15)
    engine.source.handle_line("T 0000", time.monotonic())  # kein Rotlicht: zurück auf das Programm
    time.sleep(0.15)
    engine.source.handle_line("T 1000", time.monotonic())  # Kontakt 1 ist Kamera 3
    time.sleep(0.15)
    engine.stop_recording()
    d = client.get("/api/detail").json
    assert [(c["input"], c["name"]) for c in d["clips"]] == [(0, "Programm"), (1, "Kamera 1"), (0, "Programm"), (3, "Kamera 3")]
    assert d["config"]["program"]["enabled"] and [c["tally"] for c in d["config"]["cameras"]] == [4, 2, 1]
    assert client.post("/api/cut/0").json == {"program": 0}            # Programm auch von Hand wählbar
    cfg["cameras"][1]["tally"] = 4                         # doppelte Tally-Nummer
    assert client.put("/api/config", json={"config": cfg}).status_code == 400
    engine.shutdown()
