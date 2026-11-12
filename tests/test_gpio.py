"""Tally-Kontakte über Arduino: Sketch (auf dem Rechner übersetzt), serielle Quelle, Auswertung."""
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from edlelch.engine import Engine
from edlelch.sources import GpioSource, list_serial_ports, make_source

ROOT = Path(__file__).parent.parent


def gpio_source(cfg=None):
    log = []
    src = GpioSource(cfg or {}, lambda i, t: log.append(("cut", i, t)),
                     lambda kind, t, input_id=None, note="": log.append((kind, input_id, t)))
    src.window = None                    # Sammlungen von Hand bewerten
    return src, log


def test_lines_become_cuts_dissolves_and_dve():
    src, log = gpio_source()

    def line(t, text):
        assert src.handle_line(text, t, "test")
        src.flush()

    assert src.handle_line("EDLELCH GPIO 1 8", 0.0, "test")
    line(1.0, "T 10000000")              # Kamera 1
    line(2.0, "T 01000000")              # harter Schnitt auf 2
    line(3.0, "T 01100000")              # 3 kommt dazu: Blende
    line(3.5, "T 01100000")              # Lebenszeichen ohne Änderung
    line(4.0, "T 00100000")              # 2 aus: Blende fertig
    line(5.0, "T 10110000")              # drei rot: DVE
    line(6.0, "T 00010000")              # DVE vorbei, Kamera 4
    assert [(k, i) for k, i, _ in log] == [("cut", 1), ("cut", 2), ("cut", 3), ("mixend", 3),
                                           ("dve", None), ("dveend", None), ("cut", 4)]
    assert [t for _, _, t in log] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 6.0]
    assert src.connected and "8 Eingänge" in src.info and "geschlossen: 4" in src.info


def test_garbage_is_ignored_and_inversion_works():
    src, log = gpio_source({"gpio_invert": True})
    for bad in ("", "T", "T 01x0", "hello", "T 0 1"):
        assert not src.handle_line(bad, 0.0)
    assert log == [] and not src.connected
    src.handle_line("T 1011", 1.0)       # invertiert: nur Eingang 2 ist auf Sendung
    src.flush()
    assert [(k, i) for k, i, _ in log] == [("cut", 2)]


def test_reads_from_a_serial_port_and_stamps_arrival(tmp_path):
    """Echter Weg über pyserial, der Arduino ist ein Pseudo-Terminal."""
    pytest.importorskip("serial")
    master, slave = os.openpty()
    events = []
    src = GpioSource({"gpio_port": os.ttyname(slave)}, lambda i, t: events.append((i, t)))
    src.RETRY = 0.2
    src.start()
    try:
        deadline = time.time() + 5
        asked = b""
        while b"?" not in asked and time.time() < deadline:     # Programm fragt nach dem Stand
            asked += os.read(master, 16)
        assert b"?" in asked
        os.write(master, b"EDLELCH GPIO 1 4\nT 1000\n")
        time.sleep(0.3)
        t_sent = time.monotonic()
        os.write(master, b"T 01")        # Zeile kommt in zwei Stücken an
        time.sleep(0.05)
        os.write(master, b"00\r\n")
        time.sleep(0.3)
        assert [i for i, _ in events] == [1, 2]
        assert 0.03 <= events[1][1] - t_sent <= 0.12             # gestempelt, als die Zeile vollständig war
        assert src.status()["connected"] and "4 Eingänge" in src.status()["info"]
    finally:
        src.stop()
        time.sleep(0.4)
        os.close(master)
        os.close(slave)


def test_missing_arduino_is_reported_and_retried():
    pytest.importorskip("serial")
    src, _ = gpio_source({"gpio_port": "/dev/gibt-es-nicht"})
    src.RETRY = 0.1
    src.start()
    time.sleep(0.3)
    assert not src.connected and "/dev/gibt-es-nicht" in src.info
    src.stop()


def test_engine_logs_cuts_from_contacts(tmp_path):
    e = Engine(tmp_path, audio=False)
    e.save_settings({"source": {"type": "gpio", "gpio_port": "/dev/gibt-es-nicht"}})
    assert isinstance(e.source, GpioSource) and e.state()["source"]["label"] == "GPIO"
    e.source.handle_line("T 1000", time.monotonic())
    time.sleep(0.1)
    e.start_recording()
    time.sleep(0.2)
    e.source.handle_line("T 0100", time.monotonic())
    time.sleep(0.2)
    e.stop_recording()
    assert [c.input for c in e.timeline()[1].clips] == [1, 2]
    e.shutdown()


def test_port_list_and_factory():
    assert isinstance(list_serial_ports(), list)
    assert all({"device", "description", "likely"} <= set(p) for p in list_serial_ports())
    assert isinstance(make_source({"source": {"type": "gpio"}}, lambda *a: None, lambda: []), GpioSource)


@pytest.mark.skipif(shutil.which("c++") is None, reason="kein C++-Compiler")
def test_arduino_sketch_on_the_host(tmp_path):
    """Den Sketch mit einer nachgebildeten Arduino-Umgebung übersetzen und sein Verhalten prüfen."""
    binary = tmp_path / "sketch"
    subprocess.run(["c++", "-std=c++11", "-Wall", "-Wextra", "-Werror", "-x", "c++",
                    str(ROOT / "tests/arduino_host/host.cpp"), "-o", str(binary)], check=True)
    script = "\n".join([
        "100 pin 2 0",                   # Kontakt 1 schließt …
        "101 pin 2 1", "102 pin 2 0", "103 pin 2 1", "104 pin 2 0",     # … und prellt
        "200 pin 3 0",                   # Kontakt 2 dazu
        "230 pin 2 1",                   # Kontakt 1 öffnet
        "300 pin 4 0", "302 pin 4 1",    # kurzer Impuls auf Kontakt 3
        "1500 rx ?",
        "2400 end"]) + "\n"
    out = subprocess.run([str(binary)], input=script, capture_output=True, text=True, check=True).stdout
    lines = [(int(a), b) for a, b in (row.split(" ", 1) for row in out.splitlines())]
    t0 = lines[0][0]                     # setup() wartet 20 ms
    assert lines[:2] == [(t0, "EDLELCH GPIO 1 8"), (t0, "T 00000000")]
    changes = [x for x in lines[2:] if x[0] < 400]
    assert changes == [(100, "T 10000000"),          # sofort gemeldet, Prellen unterdrückt
                       (200, "T 11000000"), (230, "T 01000000"),
                       (300, "T 01100000"), (305, "T 01000000")]   # Impuls: nach der Sperrzeit zurück
    later = [x for x in lines if x[0] >= 400]
    assert later == [(1305, "T 01000000"),           # Lebenszeichen eine Sekunde nach der letzten Meldung
                     (1500, "EDLELCH GPIO 1 8"), (1500, "T 01000000")]    # Antwort auf die Frage
