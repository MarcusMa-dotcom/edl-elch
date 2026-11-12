import threading
import time

import numpy as np
import pytest

from edlelch.clock import FREEWHEEL, LOCKED, MasterClock
from edlelch.engine import Engine
from edlelch.ltc.audio import LTCReader
from edlelch.ltc.decoder import LTCDecoder
from edlelch.ltc.generator import generate
from edlelch.sources import TslSource
from edlelch.timecode import RATES, tc_to_frames

R25 = RATES["25"]


def run_reader(signal, sr, rate_key="auto", block=512, jitter=0.0, adc=True):
    """Signal so durch den Decoder-Thread schicken, wie es der Audio-Callback täte."""
    clock = MasterClock()
    reader = LTCReader(clock)
    reader.forced_rate = RATES.get(rate_key)
    rng = np.random.default_rng(7)
    t0 = time.monotonic() - len(signal) / sr
    th = threading.Thread(target=reader._decode_loop, args=(LTCDecoder(sr), float(sr)), daemon=True)
    th.start()
    for i in range(0, len(signal), block):
        chunk = signal[i:i + block]
        late = abs(rng.normal(0, jitter)) if jitter else 0.0
        t_cb = t0 + (i + len(chunk)) / sr + late        # Callback kommt nach dem Block
        if adc:                                          # ADC-Zeit sagt, wann der Block begann
            item = (chunk, t_cb, 100.0 + i / sr, 100.0 + (i + len(chunk)) / sr + late)
        else:                                            # Treiber liefert keine ADC-Zeit
            item = (chunk, t_cb, 0.0, 0.0)
        reader._q.put(item, timeout=5)
    deadline = time.time() + 10
    while not reader._q.empty() and time.time() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    reader._stop.set()
    th.join(timeout=5)
    assert reader._q.empty() and not th.is_alive()
    return clock, reader, t0


@pytest.mark.parametrize("key,sr", [("25", 48000), ("29.97df", 48000), ("23.976", 44100), ("30", 48000)])
def test_audio_chain_maps_time_to_the_right_frame(key, sr):
    rate = RATES[key]
    start = tc_to_frames("10:00:00:00", rate)
    signal = generate(start, 150, rate, sr)
    clock, reader, t0 = run_reader(signal, sr, jitter=0.002)
    assert reader.status()["rate"] == key
    frame_len = 1.0 / rate.fps
    for k in (20, 77, 140):
        for where in (0.15, 0.5, 0.85):          # Anfang, Mitte, Ende des Bildes
            r = clock.read(t0 + (k + where) * frame_len)
            assert r.frames == start + k, (k, where)
            assert r.rate == rate
    assert clock.read().state in (LOCKED, FREEWHEEL)     # je nach Laufzeit des Tests schon wieder ohne Signal


def test_audio_chain_without_adc_time_is_within_one_block():
    start = tc_to_frames("10:00:00:00", R25)
    signal = generate(start, 100, R25, 48000)
    clock, reader, t0 = run_reader(signal, 48000, block=256, adc=False)
    assert clock.read(t0 + 60.5 / 25).frames == start + 60


def test_forced_rate_rejects_wrong_frames():
    signal = generate(tc_to_frames("10:00:00:00", RATES["30"]), 90, RATES["30"], 48000)
    clock, reader, t0 = run_reader(signal, 48000, rate_key="25")
    # Frames 25 bis 29 gibt es bei 25 fps nicht, sie werden verworfen statt falsch gezählt
    assert reader.status()["rate"] == "25"


def test_single_bad_frame_does_not_switch_the_rate():
    df = RATES["29.97df"]
    start = tc_to_frames("10:00:40;00", df)

    def clear_drop_bit(n, bits):
        if n in (60, 61, 90):            # gestörte Bilder: Drop-Frame-Bit fehlt
            bits[10] = 0

    signal = generate(start, 150, df, 48000, mutate=clear_drop_bit)
    clock, reader, t0 = run_reader(signal, 48000)
    assert reader.status()["rate"] == "29.97df"
    assert clock.jumps == 0
    assert clock.read(t0 + 100.5 / df.fps).frames == start + 100


def test_rate_change_is_followed_after_half_a_second():
    a = generate(tc_to_frames("10:00:00:00", R25), 60, R25, 48000)
    r24 = RATES["24"]
    b = generate(tc_to_frames("11:00:00:00", r24), 80, r24, 48000)
    clock, reader, t0 = run_reader(np.concatenate([a, np.zeros(4800, dtype=np.float32), b]), 48000)
    assert reader.status()["rate"] == "24"
    assert clock.read().rate == r24


@pytest.fixture
def engine(tmp_path):
    e = Engine(tmp_path, audio=False)
    yield e
    e.shutdown()


def test_engine_logs_cuts_and_markers(engine):
    engine.on_program(1)
    engine.start_recording()
    time.sleep(0.25)
    engine.on_program(2)
    engine.on_program(2)                       # gleiche Kamera noch einmal: kein Schnitt
    time.sleep(0.25)
    m = engine.add_marker(0, "Test")
    engine.on_program(3)
    time.sleep(0.25)
    engine.stop_recording()
    _, tl = engine.timeline()
    assert [c.input for c in tl.clips] == [1, 2, 3]
    assert all(a.rec_out == b.rec_in for a, b in zip(tl.clips, tl.clips[1:]))
    assert all(4 <= c.duration <= 9 for c in tl.clips)
    assert len(tl.markers) == 1 and tl.markers[0].note == "Test" and m["tc"]
    with pytest.raises(RuntimeError):
        engine.add_marker(0)
    names = {engine.export(f)[0] for f in ("edl", "fcp7xml", "fcpxml", "ale", "avid_markers", "resolve_markers", "csv")}
    assert len(names) == 7
    assert len(engine.export_all()) == 7


def test_engine_uses_event_time_not_processing_time(engine):
    engine.on_program(1)
    engine.start_recording()
    time.sleep(0.4)
    past = time.monotonic() - 0.2              # Ereignis lag 5 Frames zurück
    engine.on_program(2, past)
    now_frames = engine.clock.read().frames
    cut = [e for e in engine.store.events(engine.session_id) if e.kind == "cut"][0]
    assert 4 <= now_frames - cut.frames <= 6
    engine.stop_recording()


def test_offsets_can_be_changed_after_recording(engine):
    engine.on_program(1)
    engine.start_recording()
    time.sleep(0.2)
    engine.on_program(2)
    time.sleep(0.2)
    engine.stop_recording()
    _, before = engine.timeline()
    cfg = engine.config()
    cfg["cameras"][1]["offset"] = -2
    cfg["global_offset"] = 1
    engine.save_config(cfg)
    _, after = engine.timeline()
    assert after.clips[1].rec_in == before.clips[1].rec_in + 1
    assert after.clips[1].src_in == after.clips[1].rec_in - 2
    assert after.clips[0].src_in == after.clips[0].rec_in


def test_database_file_is_complete_after_stop(tmp_path):
    """Nach dem Stopp muss die .sqlite-Datei allein genügen (ohne -wal daneben)."""
    import shutil
    e = Engine(tmp_path / "a", audio=False)
    e.on_program(1)
    e.start_recording()
    time.sleep(0.15)
    e.on_program(2)
    time.sleep(0.15)
    e.stop_recording()
    (tmp_path / "b").mkdir()
    shutil.copy(tmp_path / "a" / "edlelch.sqlite", tmp_path / "b" / "edlelch.sqlite")   # nur die eine Datei
    e._stop.set()                              # Programm wird hart beendet
    copy = Engine(tmp_path / "b", audio=False)
    assert [c.input for c in copy.timeline()[1].clips] == [1, 2]
    copy.shutdown()
    e.shutdown()


def test_recovery_after_crash(tmp_path):
    e = Engine(tmp_path, audio=False)
    e.on_program(1)
    e.start_recording()
    time.sleep(0.1)
    e.on_program(2)
    start = e.store.events(e.session_id)[0].frames
    e.store.kv_set("heartbeat", {"session": e.session_id, "frames": start + 100})
    e._stop.set()                              # Absturz: kein Stopp-Ereignis
    e.store.close()
    e2 = Engine(tmp_path, audio=False)
    _, tl = e2.timeline()
    assert not e2.recording
    assert [c.input for c in tl.clips] == [1, 2] and tl.clips[-1].rec_out == start + 100
    e2.shutdown()


def tsl_source():
    """TSL-Quelle ohne Netzwerk: Sammlungen werden von Hand bewertet."""
    log = []
    src = TslSource({}, lambda i, t: log.append(("cut", i, t)),
                    lambda kind, t, input_id=None, note="": log.append((kind, input_id, t)))
    src.window = None

    def step(t, **tally):               # step(1.0, c2=True, c1=False): eine Sammlung zur Zeit t
        for name, on in tally.items():
            src.set_tally(int(name[1:]), on, t)
        src.flush()

    return log, step


def test_tsl_hard_cuts_in_either_packet_order():
    log, step = tsl_source()
    step(1.0, c1=True)
    step(2.0, c1=False, c2=True)        # Mischer meldet erst "1 aus", dann "2 an"
    step(3.0, c3=True, c2=False)        # oder umgekehrt
    step(4.0, c3=False)                 # nichts mehr rot: letzter Stand bleibt
    assert log == [("cut", 1, 1.0), ("cut", 2, 2.0), ("cut", 3, 3.0)]


def test_tsl_two_red_is_a_dissolve():
    log, step = tsl_source()
    step(1.0, c1=True)
    step(2.0, c2=True)                  # 1 und 2 rot: Blende beginnt
    step(2.5, c1=False)                 # 1 aus: Blende fertig
    assert log == [("cut", 1, 1.0), ("cut", 2, 2.0), ("mixend", 2, 2.5)]


def test_tsl_aborted_dissolve_goes_back():
    log, step = tsl_source()
    step(1.0, c1=True)
    step(2.0, c2=True)
    step(2.3, c2=False)                 # Blende zurückgenommen
    assert log == [("cut", 1, 1.0), ("cut", 2, 2.0), ("cut", 1, 2.3)]


def test_tsl_more_than_two_red_is_a_dve_without_cut():
    log, step = tsl_source()
    step(1.0, c1=True)
    step(2.0, c2=True, c3=True)         # drei rot: DVE, kein Schnitt
    step(3.0, c2=False)                 # noch zwei rot: gehört weiter zum Effekt
    step(4.0, c3=False)                 # wieder nur Kamera 1
    assert log == [("cut", 1, 1.0), ("dve", None, 2.0), ("dveend", None, 4.0)]
    step(5.0, c2=True, c3=True)
    step(6.0, c1=False, c2=False)       # Effekt endet auf Kamera 3: dort ein Schnitt
    assert log[3:] == [("dve", None, 5.0), ("dveend", None, 6.0), ("cut", 3, 6.0)]


def test_tsl_changes_within_the_window_count_as_one():
    cuts = []
    src = TslSource({}, lambda i, t: cuts.append((i, t)), lambda *a, **k: cuts.append(a[0]))
    src.set_tally(1, True, 10.0)
    time.sleep(0.06)
    src.set_tally(2, True, 20.0)        # harter Schnitt, in zwei Meldungen kurz nacheinander
    time.sleep(0.005)
    src.set_tally(1, False, 20.005)
    time.sleep(0.06)
    assert cuts == [(1, 10.0), (2, 20.0)]   # keine Blende, Zeitstempel der ersten Meldung


def test_engine_stores_dissolve_and_dve(engine):
    engine.on_program(1)
    engine.start_recording()
    time.sleep(0.2)
    t1 = time.monotonic()
    engine.on_program(2, t1)
    engine.on_signal("mixend", t1 + 0.4, 2)            # 10 Bilder Blende
    time.sleep(0.6)
    engine.on_signal("dve", note="Kameras 1, 2, 3")
    time.sleep(0.2)
    engine.on_signal("dveend")
    engine.on_signal("mixend", None, 4)                # passt nicht zum Programm: ignoriert
    engine.stop_recording()
    _, tl = engine.timeline()
    assert [c.input for c in tl.clips] == [1, 2]
    assert tl.clips[1].transition in (9, 10, 11) and tl.clips[0].transition == 0
    dve = [m for m in tl.markers if m.type == -1]
    assert len(dve) == 1 and dve[0].label == "DVE" and 4 <= dve[0].duration <= 6
    assert "Kameras 1, 2, 3" in dve[0].note
    edl = engine.export("edl")[1]
    assert f"V     D    {tl.clips[1].transition:03d} " in edl and "* TO CLIP NAME:" in edl


@pytest.mark.parametrize("protocol", ["v3.1", "v5.0"])
def test_tsl_over_udp_with_tallytapir(protocol):
    tallytapir = pytest.importorskip("tallytapir")
    import socket
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    cuts = []
    src = TslSource({"tsl_port": port, "tsl_first_address": 0}, lambda i, t: cuts.append(i))
    src.start()
    assert src.connected, src.info
    red, off = tallytapir.Tally.RED, tallytapir.Tally.OFF
    with tallytapir.Sender.udp("127.0.0.1", port, protocol=protocol) as sender:
        for address, lamp in [(0, red), (0, off), (2, red)]:
            sender.send(address, f"CAM {address + 1}", right=lamp)
            time.sleep(0.1)
    deadline = time.time() + 2
    while cuts != [1, 3] and time.time() < deadline:
        time.sleep(0.02)
    src.stop()
    assert cuts == [1, 3]


def test_tsl_tcp_with_fixed_protocol_is_not_delayed():
    """Über TCP wartet die automatische Erkennung bei einem einzelnen V3.1-Paket 0,1 s.
    Mit fest eingestelltem Protokoll muss der Wechsel sofort gemeldet werden."""
    tallytapir = pytest.importorskip("tallytapir")
    import socket
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    seen = []
    src = TslSource({"tsl_transport": "tcp", "tsl_protocol": "v3.1", "tsl_port": port},
                    lambda i, t: seen.append((i, t)))
    src.start()
    assert src.connected, src.info
    delays = []
    with tallytapir.Sender.tcp("127.0.0.1", port, protocol="v3.1") as sender:
        sender.send(0, "CAM 1", right=tallytapir.Tally.RED)
        time.sleep(0.3)
        for address in (1, 2, 3):
            sent = time.monotonic()
            sender.send(address, "CAM", right=tallytapir.Tally.RED)     # einzelne 18-Byte-Pakete
            sender.send(address - 1, "CAM", right=tallytapir.Tally.OFF)
            deadline = time.time() + 1
            while len(seen) < address + 1 and time.time() < deadline:
                time.sleep(0.002)
            delays.append(seen[-1][1] - sent)
            time.sleep(0.25)
    src.stop()
    assert [i for i, _ in seen] == [1, 2, 3, 4]
    assert max(delays) < 0.03, delays
    assert any("rot" in e["text"] for e in src.trace)


def test_sim_plan_is_repeatable_and_ordered():
    from edlelch.sim import make_plan
    a = make_plan(R25, 900000, 120, 4, seed=5)
    assert a == make_plan(R25, 900000, 120, 4, seed=5)
    cuts = [e for e in a if e["kind"] == "cut"]
    assert len(cuts) > 15 and all(y["n"] - x["n"] >= 5 for x, y in zip(cuts, cuts[1:]))
    assert all(x["input"] == y["from"] for x, y in zip(cuts, cuts[1:]))
    assert [e["n"] for e in a] == sorted(e["n"] for e in a)


def test_web_api(tmp_path):
    from edlelch.server import create_app
    engine = Engine(tmp_path, audio=False)
    client = create_app(engine).test_client()          # vom eigenen Rechner: Admin ohne Anmeldung
    assert "EDL-Elch" in client.get("/").get_data(as_text=True)
    assert client.get("/api/marker/1").status_code == 409          # Aufnahme läuft nicht
    assert client.get("/api/cut/1").json == {"program": 1}
    assert client.get("/api/record/toggle").json == {"recording": True, "switched": True}
    # doppelt gesendeter Tastendruck (Stream Deck prellt): zählt als einer, die Aufnahme läuft weiter
    assert client.get("/api/record/toggle").json == {"recording": True, "switched": False}
    assert client.post("/api/record/start").json == {"recording": True}      # start bei laufender Aufnahme: ohne Wirkung
    assert [e.kind for e in engine.store.events(engine.session_id)] == ["start"]
    time.sleep(0.15)
    client.post("/api/cut/4")
    assert client.get("/api/marker/2?note=Applaus").status_code == 200
    assert client.get("/api/marker/9").status_code == 404
    assert client.put("/api/settings", json={"rate": "25"}).status_code == 409
    time.sleep(0.15)
    s = client.get("/api/state").json
    assert s["recording"] and s["program"] == 4 and s["clock"] == "system"
    assert client.post("/api/record/stop").json == {"recording": False}
    d = client.get("/api/detail").json
    assert [c["input"] for c in d["clips"]] == [1, 4] and d["markers"][0]["note"] == "Applaus"
    cfg = d["config"]
    cfg["cameras"][3]["offset"] = 2
    cfg["cameras"][3]["reel"] = "ISO 4"
    assert client.put("/api/config", json={"name": "Probe", "config": cfg}).status_code == 200
    r = client.get("/api/export/edl")
    assert "Probe.edl" in r.headers["Content-Disposition"]
    assert "TITLE: Probe" in r.get_data(as_text=True) and "ISO_4" in r.get_data(as_text=True) and "* EDL-ELCH OFFSET: +2 FRAMES" in r.get_data(as_text=True)
    for fmt in ("fcp7xml", "fcpxml", "ale", "avid_markers", "resolve_markers", "csv"):
        assert client.get(f"/api/export/{fmt}").status_code == 200
    assert client.get("/api/export/nope").status_code == 404
    log = client.get("/api/source/log").json
    assert [e["input"] for e in log["program"]] == [1, 4] and log["program"][0]["origin"].startswith("von Hand")
    mid = d["markers"][0]["event_id"]
    assert client.delete(f"/api/events/{mid}").status_code == 200
    assert client.get("/api/detail").json["markers"] == []
    new = client.post("/api/sessions", json={"name": "Zweite"}).json["id"]
    d2 = client.get("/api/detail").json
    assert d2["session"]["id"] == new and d2["clips"] == [] and d2["config"]["cameras"][3]["offset"] == 2
    engine.shutdown()
