"""Quellen für das Programmsignal: ATEM, TSL-Tally, Tally-Kontakte über Arduino, Simulator, manuell.

Jede Quelle läuft in eigenen Threads und meldet einen Wechsel über
emit(eingang, zeitpunkt). Der Zeitpunkt wird sofort beim Eintreffen mit
time.monotonic() genommen, die Umrechnung in Timecode macht die Engine.
"""
from __future__ import annotations

import random
import threading
import time
from collections import deque
from typing import Callable

from .log import log
from .store import PROGRAM_INPUT

Emit = Callable[[int, float], None]
# signal(art, zeitpunkt, eingang, notiz): "mixend" Ende einer Blende, "dve"/"dveend" DVE-Effekt
Signal = Callable[..., None]


class Source:
    type = "manual"
    label = "Manuell"

    def __init__(self, cfg: dict, emit: Emit, signal: Signal | None = None):
        self.cfg = cfg
        self.emit = emit
        self.signal: Signal = signal or (lambda *a, **k: None)
        self.connected = False
        self.info = ""
        self._stop = threading.Event()
        self.trace: deque = deque(maxlen=500)   # was zuletzt empfangen wurde, zur Fehlersuche
        # Von der Engine gesetzt: Tally-Nummer -> Kamera (None = jede Nummer ist ihre eigene Kamera)
        # und ob ohne Kamera auf Sendung auf den Programm-Feed zurückgefallen wird.
        self.cameras: Callable[[], dict[int, int] | None] = lambda: None
        self.fallback: Callable[[], bool] = lambda: False
        self._unknown: set[int] = set()

    def camera(self, tally_id: int) -> int | None:
        """Kamera zu einer Tally-Nummer der Quelle. None: gehört zu keiner eingerichteten Kamera."""
        table = self.cameras()
        if table is None:
            return tally_id
        cam = table.get(tally_id)
        if cam is None and tally_id not in self._unknown:
            self._unknown.add(tally_id)
            self.note(f"Tally-Nummer {tally_id} gehört zu keiner eingerichteten Kamera und wird nicht gewertet")
        return cam

    def note(self, text: str) -> None:
        self.trace.append({"wall": time.time(), "text": text})
        log.info("Quelle %s: %s", self.label, text)

    def start(self) -> None:
        self.connected = True
        self.info = "Schnitt per Klick oder Adresse /api/cut/<Eingang>"

    def stop(self) -> None:
        self._stop.set()
        self.connected = False

    def status(self) -> dict:
        return {"type": self.type, "label": self.label, "connected": self.connected, "info": self.info}


class SimulatorSource(Source):
    """Schaltet zufällig zwischen den eingerichteten Kameras um (zum Ausprobieren)."""
    type = "sim"
    label = "Simulator"

    def __init__(self, cfg: dict, emit: Emit, inputs: Callable[[], list[int]], signal: Signal | None = None):
        super().__init__(cfg, emit, signal)
        self._inputs = inputs

    def start(self) -> None:
        self.connected = True
        self.info = "Zufällige Schnitte alle 1,5 bis 5 Sekunden"
        threading.Thread(target=self._run, name="sim-source", daemon=True).start()

    def _run(self) -> None:
        last = None
        while not self._stop.wait(random.uniform(1.5, 5.0)):
            choices = [i for i in self._inputs() if i != last] or [1]
            last = random.choice(choices)
            self.emit(last, time.monotonic())


class AtemSource(Source):
    """Program-Bus eines Blackmagic ATEM über das Netzwerk (Bibliothek bmdwire/atemwire)."""
    type = "atem"
    label = "ATEM"
    RETRY = 3.0

    def start(self) -> None:
        threading.Thread(target=self._run, name="atem-source", daemon=True).start()

    def program_source(self, source_id: int, t: float) -> None:
        """Der Program-Bus zeigt jetzt den Eingang source_id des Mischers."""
        cam = self.camera(source_id)
        self.note(f"Program-Bus auf Eingang {source_id}" + ("" if cam is not None else " (keine Kamera)"))
        if cam is not None:
            self.emit(cam, t)
        elif self.fallback():
            self.emit(PROGRAM_INPUT, t)       # keine Kamera auf Sendung: Programm-Feed

    def _run(self) -> None:
        ip = (self.cfg.get("atem_ip") or "").strip()
        me = int(self.cfg.get("atem_me", 0) or 0)
        if not ip:
            self.info = "Keine IP-Adresse eingetragen"
            return
        try:
            from atemwire import ATEM
        except Exception as e:
            self.info = f"Bibliothek bmdwire fehlt: {e}"
            return
        while not self._stop.is_set():
            atem = None
            try:
                self.info = f"Verbinde mit {ip} …"
                atem = ATEM(ip, ready_timeout=8)
                proto = atem.raw.protocol

                def on_program(field, _me=me):
                    t = time.monotonic()      # zuerst die Zeit, dann alles andere
                    if int(field.index) == _me:
                        self.program_source(int(field.source), t)

                proto.on(f"change:program-bus-input:{me}", on_program)
                self.program_source(int(atem.get_program_source(me)), time.monotonic())
                self.connected = True
                self.info = f"{atem.product_name} ({ip}), M/E {me + 1}"
                while not self._stop.wait(0.5):
                    if not atem.connected:
                        raise RuntimeError("Verbindung verloren")
            except Exception as e:
                self.connected = False
                self.info = f"{ip}: {e}. Neuer Versuch in {self.RETRY:.0f} s"
            finally:
                self.connected = False
                if atem is not None:
                    try:
                        atem.close()
                    except Exception:
                        pass
            self._stop.wait(self.RETRY)


class TallySource(Source):
    """Gemeinsame Auswertung für alle Quellen, die je Kamera ein Rotlicht melden (TSL, Kontakte).

    Auswertung der roten Kameras:
      eine rot           harter Schnitt auf diese Kamera
      zwei rot           weiche Blende: Schnitt auf die neue Kamera, beim Erlöschen
                         der alten meldet die Quelle das Ende der Blende
      mehr als zwei rot  DVE-Effekt, nicht abbildbar: kein Schnitt, nur ein Hinweis
      keine rot          der letzte Stand bleibt stehen. Mit eingeschaltetem Rückfall: Schnitt
                         auf den Programm-Feed, sobald eine Zehntelsekunde lang keine Kamera rot war

    Gewertet werden nur Tally-Nummern, die zu einer eingerichteten Kamera gehören. Anzeigen für
    Programm, Vorschau oder andere Quellen des Mischers stören die Auswertung so nicht.

    Ein Mischer meldet einen Wechsel als mehrere Anzeigen kurz nacheinander. Deshalb
    wird der Zeitpunkt der ersten Änderung gestempelt und der neue Stand erst nach
    einer kurzen Sammelzeit (window) bewertet. Sonst sähe ein harter Schnitt wie eine
    Blende aus und der Beginn eines DVE wie ein Schnitt.
    """

    def __init__(self, cfg: dict, emit: Emit, signal: Signal | None = None):
        super().__init__(cfg, emit, signal)
        self._lock = threading.Lock()
        self._on: dict[int, bool] = {}
        self._stable: set[int] = set()        # rote Kameras beim letzten bewerteten Stand
        self._current: int | None = None
        self._mix: tuple[int, int] | None = None   # laufende Blende (von, nach)
        self._dve = False
        self._burst_t: float | None = None
        self.window: float | None = 0.02      # Sammelzeit in Sekunden, None = nur von Hand (Tests)
        self._idle_t: float | None = None     # seit wann keine Kamera rot ist (Rückfall auf Programm)
        self.fallback_delay: float | None = 0.1   # so lange ohne Rotlicht, bis das Programm gilt; None = sofort

    def set_tally(self, tally_id: int, on: bool, t: float, origin: str = "") -> None:
        input_id = self.camera(tally_id)
        if input_id is None:
            return
        with self._lock:
            if self._on.get(input_id, False) == on:
                return
            self._on[input_id] = on
            self.note(f"Eingang {input_id} {'rot' if on else 'aus'}  ({origin})")
            if self._burst_t is not None:
                return                      # gehört zur laufenden Sammlung
            self._burst_t = t
            if self.window is None:
                return
        timer = threading.Timer(self.window, self.flush)
        timer.daemon = True
        timer.start()

    def flush(self) -> None:
        """Den gesammelten Stand bewerten. Zeitstempel ist die erste Änderung der Sammlung."""
        with self._lock:
            t = self._burst_t
            self._burst_t = None
            if t is None:
                return
            old = self._stable
            new = {i for i, v in self._on.items() if v}
            self._stable = new
            if new == old:
                return
            count = len(new)
            if count:
                self._idle_t = None         # wieder eine Kamera rot: kein Rückfall
            if self._dve:
                if count <= 1:              # DVE vorbei
                    self._dve = False
                    self.signal("dveend", t)
                    if count == 1:
                        self._switch(next(iter(new)), t)
                    else:
                        self._none_red(t)
                return
            if count >= 3:
                self._dve = True
                self._mix = None
                self.signal("dve", t, None, "Kameras " + ", ".join(str(i) for i in sorted(new)))
                return
            if count == 2:
                added = new - old
                if self._current in new and len(added) == 1:
                    to = next(iter(added))          # zweite Kamera kommt dazu: Blende beginnt
                    self._mix = (self._current, to)
                    self._switch(to, t)
                elif self._current not in new:      # Sprung auf zwei neue Kameras: nicht eindeutig
                    self._mix = None
                    self._switch(min(added or new), t)
            elif count == 1:
                only = next(iter(new))
                if self._mix is not None and only == self._mix[1] == self._current:
                    self.signal("mixend", t, only)  # alte Kamera ist aus: Blende fertig
                else:
                    self._switch(only, t)           # harter Schnitt oder abgebrochene Blende
                self._mix = None
            else:
                self._none_red(t)

    def _none_red(self, t: float) -> None:
        """Keine Kamera ist rot (Aufruf mit gehaltener Sperre). Ohne Rückfall bleibt der letzte Stand stehen."""
        self._mix = None
        if not self.fallback() or self._current == PROGRAM_INPUT:
            return
        if self.fallback_delay is None:
            self._switch(PROGRAM_INPUT, t)
            return
        # Erst werten, wenn es dabei bleibt: Meldet der Mischer bei einem harten Schnitt die alte Kamera
        # aus und die neue etwas später an, entstünde sonst ein kurzer Clip auf dem Programm.
        self._idle_t = t
        timer = threading.Timer(self.fallback_delay, self._idle_check, args=(t,))
        timer.daemon = True
        timer.start()

    def _idle_check(self, t: float) -> None:
        with self._lock:
            if self._idle_t == t and not self._stable and not any(self._on.values()):
                self._idle_t = None
                self._switch(PROGRAM_INPUT, t)      # gestempelt, als die letzte Kamera erlosch

    def _switch(self, input_id: int, t: float) -> None:
        if input_id != self._current:
            self._current = input_id
            self.emit(input_id, t)


class TslSource(TallySource):
    """TSL UMD V3.1, V4.0 und V5.0 über UDP oder TCP (Bibliothek tallytapir).

    Eine Anzeige gilt als "auf Sendung", wenn bei V4.0/V5.0 eine ihrer Lampen rot
    ist, bei V3.1 das eingestellte Tally (meist Tally 1) gesetzt ist.
    """
    type = "tsl"
    label = "TSL"

    def __init__(self, cfg: dict, emit: Emit, signal: Signal | None = None):
        super().__init__(cfg, emit, signal)
        self._receiver = None
        self._packets = 0

    def start(self) -> None:
        try:
            from tallytapir import Receiver
        except Exception as e:
            self.info = f"Bibliothek tallytapir fehlt: {e}"
            return
        transport = self.cfg.get("tsl_transport", "udp")
        port = int(self.cfg.get("tsl_port", 9800) or 9800)
        # Über TCP kommt ein Bytestrom an. Die automatische Erkennung kann ein einzelnes
        # V3.1-Paket dann erst nach 0,1 s Ruhe von einem V4.0-Anfang unterscheiden, der
        # Schnitt würde entsprechend spät gestempelt. Mit festem Protokoll entfällt das.
        protocol = self.cfg.get("tsl_protocol", "auto") or "auto"
        try:
            self._receiver = Receiver(transport, port=port, protocol=protocol,
                                      on_packet=self._packet, on_error=self._error)
            self._receiver.start()
            self.connected = True
            self.info = f"Lausche auf {transport.upper()}-Port {port}"
            if transport == "tcp" and protocol == "auto":
                self.info += " (Protokoll fest einstellen, sonst bis 0,1 s Verzögerung)"
        except Exception as e:
            self.connected = False
            self.info = f"TSL-Empfang nicht möglich: {e}"

    def stop(self) -> None:
        super().stop()
        if self._receiver is not None:
            try:
                self._receiver.stop()
            except Exception:
                pass
            self._receiver = None

    def _error(self, message: str) -> None:
        self.info = message
        if self._receiver is not None and self._receiver.failed:
            self.connected = False

    def _packet(self, decoded) -> None:
        t = time.monotonic()
        first = int(self.cfg.get("tsl_first_address", 0) or 0)
        tally_no = min(4, max(1, int(self.cfg.get("tsl_tally", 1) or 1)))
        for msg in decoded.messages:
            if msg.index == 0xFFFF:
                continue
            if msg.lh is not None:
                on = 1 in (msg.lh, msg.txt, msg.rh)
            else:
                on = bool(msg.tally(tally_no))
            self.set_tally(msg.index - first + 1, on, t,
                           f"{decoded.source} {decoded.protocol} Adresse {msg.index} „{msg.text.strip()}“")
        if decoded.problems:
            self.note(f"{decoded.source}: fehlerhaftes Paket ({'; '.join(decoded.problems)})")
        self._packets += 1
        port = self.cfg.get("tsl_port", 9800)
        self.info = f"Port {port}, {decoded.protocol}, {self._packets} Pakete empfangen"


def list_serial_ports() -> list[dict]:
    """Serielle Anschlüsse des Rechners, Arduino-artige zuerst."""
    try:
        from serial.tools import list_ports
    except Exception:
        return []
    ports = []
    for p in list_ports.comports():
        text = " ".join(str(x) for x in (p.device, p.description, p.manufacturer) if x).lower()
        likely = p.vid is not None and "bluetooth" not in text
        ports.append({"device": p.device,
                      "description": "" if p.description in (None, "n/a") else p.description,
                      "likely": bool(likely)})
    ports.sort(key=lambda x: (not x["likely"], x["device"]))
    return ports


class GpioSource(TallySource):
    """Tally-Kontakte über einen Arduino am USB-Anschluss (Sketch: arduino/edlelch_gpio).

    Der Arduino meldet jede Änderung sofort als Textzeile mit 115200 Baud:
        EDLELCH GPIO 1 8      Begrüßung: Protokollversion 1, acht Eingänge
        T 01000000            Stand aller Eingänge, erstes Zeichen = Eingang 1, 1 = Kontakt geschlossen
    Den Stand wiederholt er jede Sekunde als Lebenszeichen. Der Zeitpunkt wird beim Eintreffen
    des ersten Bytes genommen, ausgewertet wird wie bei TSL (Schnitt, Blende, DVE).
    """
    type = "gpio"
    label = "GPIO"
    RETRY = 2.0
    SILENCE = 3.5         # so lange ohne Zeile: Arduino gilt als stumm

    def __init__(self, cfg: dict, emit: Emit, signal: Signal | None = None):
        super().__init__(cfg, emit, signal)
        self._lines = 0
        self._inputs = 0
        self._last_bits = ""

    def start(self) -> None:
        threading.Thread(target=self._run, name="gpio-source", daemon=True).start()

    def _find_port(self) -> str | None:
        wanted = (self.cfg.get("gpio_port") or "").strip()
        if wanted:
            return wanted
        likely = [p["device"] for p in list_serial_ports() if p["likely"]]
        return likely[0] if likely else None

    def _run(self) -> None:
        try:
            import serial
        except Exception as e:
            self.info = f"Bibliothek pyserial fehlt: {e}"
            return
        baud = int(self.cfg.get("gpio_baud", 115200) or 115200)
        while not self._stop.is_set():
            port = self._find_port()
            if port is None:
                self.connected = False
                self.info = "Kein Arduino gefunden. Anschließen oder den Anschluss fest einstellen."
                self._stop.wait(self.RETRY)
                continue
            ser = None
            try:
                ser = serial.Serial(port, baud, timeout=0.25)
                self.info = f"{port} geöffnet, warte auf den Arduino …"
                self.note(f"{port} geöffnet")
                self._read(ser, port)
            except Exception as e:
                self.info = f"{port}: {e}. Neuer Versuch in {self.RETRY:.0f} s"
                self.note(self.info)
            finally:
                self.connected = False
                if ser is not None:
                    try:
                        ser.close()
                    except Exception:
                        pass
            self._stop.wait(self.RETRY)

    def _read(self, ser, port: str) -> None:
        buf = b""
        last_line = time.monotonic()
        ask_at = last_line                      # Stand anfordern, bis der Arduino sich meldet
        understood = False
        while not self._stop.is_set():
            data = ser.read(1)                  # wartet auf das erste Byte
            t = time.monotonic()                # zuerst die Zeit, dann alles andere
            if not understood and t >= ask_at:
                ser.write(b"?")                 # ein Uno startet beim Öffnen neu und meldet sich selbst,
                ask_at = t + 1.0                # ein Leonardo oder Micro antwortet auf die Frage
            if data:
                data += ser.read(ser.in_waiting or 0)
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if self.handle_line(line.decode("ascii", "replace").strip(), t, port):
                        last_line = t
                        understood = True
                if len(buf) > 256:              # Datenmüll ohne Zeilenende (falsche Baudrate)
                    buf = b""
                    self.info = f"{port}: unlesbare Daten. Baudrate prüfen (Sketch: 115200)."
            if t - last_line > self.SILENCE:
                self.connected = False
                self.info = f"{port}: keine Daten vom Arduino. Sketch „edlelch_gpio“ aufgespielt?"
                last_line = t
                understood = False

    def handle_line(self, line: str, t: float, port: str = "") -> bool:
        """Eine Zeile des Arduino auswerten. Gibt zurück, ob sie verstanden wurde."""
        if line.startswith("EDLELCH GPIO"):
            parts = line.split()
            self._inputs = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            self.note(f"Arduino meldet sich: {line}")
            self._status(port)
            return True
        if not line.startswith("T ") or not line[2:] or set(line[2:]) - {"0", "1"}:
            if line:
                self.note(f"nicht verstanden: {line[:40]!r}")
            return False
        bits = line[2:]
        invert = bool(self.cfg.get("gpio_invert", False))
        for i, ch in enumerate(bits):
            self.set_tally(i + 1, (ch == "1") != invert, t, f"Kontakt {i + 1}")
        self._inputs = self._inputs or len(bits)
        self._last_bits = bits
        self._lines += 1
        self._status(port)
        return True

    def _status(self, port: str) -> None:
        self.connected = True
        closed = [str(i + 1) for i, ch in enumerate(self._last_bits) if ch == "1"]
        self.info = (f"Arduino an {port or 'seriellem Anschluss'}, {self._inputs} Eingänge, "
                     f"geschlossen: {', '.join(closed) if closed else 'keiner'}")


def make_source(settings: dict, emit: Emit, inputs: Callable[[], list[int]],
                signal: Signal | None = None, cameras: Callable[[], dict[int, int] | None] | None = None,
                fallback: Callable[[], bool] | None = None) -> Source:
    cfg = settings.get("source", {})
    kind = cfg.get("type", "manual")
    if kind == "atem":
        source: Source = AtemSource(cfg, emit, signal)
    elif kind == "tsl":
        source = TslSource(cfg, emit, signal)
    elif kind == "gpio":
        source = GpioSource(cfg, emit, signal)
    elif kind == "sim":
        source = SimulatorSource(cfg, emit, inputs, signal)
    else:
        source = Source(cfg, emit, signal)
    if cameras is not None:
        source.cameras = cameras
    if fallback is not None:
        source.fallback = fallback
    return source
