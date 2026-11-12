"""Quellen für das Programmsignal: ATEM, TSL-Tally, Simulator, manuell.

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

    def note(self, text: str) -> None:
        self.trace.append({"wall": time.time(), "text": text})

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
                        self.emit(int(field.source), t)

                proto.on(f"change:program-bus-input:{me}", on_program)
                self.emit(int(atem.get_program_source(me)), time.monotonic())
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


class TslSource(Source):
    """TSL UMD V3.1, V4.0 und V5.0 über UDP oder TCP (Bibliothek tallytapir).

    Eine Anzeige gilt als "auf Sendung", wenn bei V4.0/V5.0 eine ihrer Lampen rot
    ist, bei V3.1 das eingestellte Tally (meist Tally 1) gesetzt ist.

    Auswertung der roten Kameras:
      eine rot           harter Schnitt auf diese Kamera
      zwei rot           weiche Blende: Schnitt auf die neue Kamera, beim Erlöschen
                         der alten meldet die Quelle das Ende der Blende
      mehr als zwei rot  DVE-Effekt, nicht abbildbar: kein Schnitt, nur ein Hinweis

    Ein Mischer meldet einen Wechsel als mehrere Anzeigen kurz nacheinander. Deshalb
    wird der Zeitpunkt der ersten Änderung gestempelt und der neue Stand erst nach
    einer kurzen Sammelzeit (window) bewertet. Sonst sähe ein harter Schnitt wie eine
    Blende aus und der Beginn eines DVE wie ein Schnitt.
    """
    type = "tsl"
    label = "TSL"

    def __init__(self, cfg: dict, emit: Emit, signal: Signal | None = None):
        super().__init__(cfg, emit, signal)
        self._receiver = None
        self._lock = threading.Lock()
        self._on: dict[int, bool] = {}
        self._stable: set[int] = set()        # rote Kameras beim letzten bewerteten Stand
        self._current: int | None = None
        self._mix: tuple[int, int] | None = None   # laufende Blende (von, nach)
        self._dve = False
        self._burst_t: float | None = None
        self._packets = 0
        self.window: float | None = 0.02      # Sammelzeit in Sekunden, None = nur von Hand (Tests)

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

    def set_tally(self, input_id: int, on: bool, t: float, origin: str = "") -> None:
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
            if self._dve:
                if count <= 1:              # DVE vorbei
                    self._dve = False
                    self.signal("dveend", t)
                    if count == 1:
                        self._switch(next(iter(new)), t)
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
            # count == 0: nichts auf Sendung gemeldet, letzter Stand bleibt stehen

    def _switch(self, input_id: int, t: float) -> None:
        if input_id != self._current:
            self._current = input_id
            self.emit(input_id, t)


def make_source(settings: dict, emit: Emit, inputs: Callable[[], list[int]],
                signal: Signal | None = None) -> Source:
    cfg = settings.get("source", {})
    kind = cfg.get("type", "manual")
    if kind == "atem":
        return AtemSource(cfg, emit, signal)
    if kind == "tsl":
        return TslSource(cfg, emit, signal)
    if kind == "sim":
        return SimulatorSource(cfg, emit, inputs, signal)
    return Source(cfg, emit, signal)
