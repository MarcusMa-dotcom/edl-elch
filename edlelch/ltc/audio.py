"""LTC über einen Soundkarten-Eingang lesen und die Master-Clock führen.

Zwei Threads: Der Audio-Callback von PortAudio kopiert nur den Block samt
Zeitstempel in eine Warteschlange. Ein eigener Thread decodiert. Dadurch kann
weder die Decodierung noch ein anderer Programmteil den Audio-Eingang stören.
"""
from __future__ import annotations

import math
import queue
import statistics
import threading
import time
from collections import deque

from ..clock import MasterClock
from ..timecode import Rate, parts_to_frames, rate_from_measurement
from .decoder import LTCDecoder


def _sd():
    import sounddevice as sd  # erst hier, damit der Rest ohne PortAudio läuft
    return sd


class LTCReader:
    def __init__(self, clock: MasterClock):
        self.clock = clock
        self._stream = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._q: queue.Queue = queue.Queue(maxsize=400)
        self._lock = threading.Lock()
        self.forced_rate: Rate | None = None
        self._status = {
            "running": False, "device": None, "channel": 0, "samplerate": 0,
            "level_db": -120.0, "tc": None, "rate": None, "error": None, "dropped": 0,
        }

    # ---- Geräte -----------------------------------------------------------
    def devices(self) -> list[dict]:
        try:
            sd = _sd()
            if self._stream is None:
                # Geräteliste neu einlesen (PortAudio merkt sich sonst den Stand beim Start)
                sd._terminate()
                sd._initialize()
            out = []
            for i, d in enumerate(sd.query_devices()):
                if d["max_input_channels"] > 0:
                    out.append({
                        "index": i, "name": d["name"],
                        "channels": int(d["max_input_channels"]),
                        "samplerate": int(d["default_samplerate"]),
                    })
            return out
        except Exception as e:  # kein PortAudio, keine Berechtigung …
            self._set(error=f"Audiogeräte nicht lesbar: {e}")
            return []

    # ---- Start/Stopp ------------------------------------------------------
    def start(self, device_name: str | None, channel: int = 0) -> None:
        self.stop()
        try:
            sd = _sd()
            index = None
            info = None
            if device_name:
                for i, d in enumerate(sd.query_devices()):
                    if d["max_input_channels"] > 0 and d["name"] == device_name:
                        index, info = i, d
                        break
                if info is None:
                    raise RuntimeError(f"Gerät „{device_name}“ ist nicht angeschlossen")
            else:
                info = sd.query_devices(kind="input")
                index = info["index"] if "index" in info else None
            channels = int(info["max_input_channels"])
            channel = max(0, min(int(channel), channels - 1))
            sr = float(info["default_samplerate"])
            decoder = LTCDecoder(sr)
            self._stop.clear()
            while not self._q.empty():
                self._q.get_nowait()

            def callback(indata, frames, time_info, status):
                item = (indata[:, channel].copy(), time.monotonic(),
                        time_info.inputBufferAdcTime, time_info.currentTime)
                try:
                    self._q.put_nowait(item)
                except queue.Full:
                    self._status["dropped"] += 1

            self._stream = sd.InputStream(
                device=index, channels=channel + 1, samplerate=sr,
                dtype="float32", latency="low", callback=callback)
            self._stream.start()
            self._thread = threading.Thread(
                target=self._decode_loop, args=(decoder, sr), name="ltc-decoder", daemon=True)
            self._thread.start()
            self._set(running=True, device=info["name"], channel=channel,
                      samplerate=int(sr), error=None, tc=None, rate=None)
        except Exception as e:
            self._stream = None
            self._set(running=False, error=str(e))

    def stop(self) -> None:
        self._stop.set()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._set(running=False, level_db=-120.0)

    # ---- Decodierung ------------------------------------------------------
    def _decode_loop(self, decoder: LTCDecoder, sr: float) -> None:
        lengths: deque[float] = deque(maxlen=50)
        drops: deque[bool] = deque(maxlen=25)      # Drop-Frame-Bit der letzten Bilder
        detected: Rate | None = None
        streak = 0
        peak_hold = 0.0
        pos = 0
        while not self._stop.is_set():
            try:
                block, t_cb, adc, cur = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            n = len(block)
            # Aufnahmezeitpunkt des ersten Abtastwerts auf der Rechneruhr
            if adc > 0 and cur > 0 and 0 <= cur - adc < 1.0:
                t_first = t_cb - (cur - adc)
            else:
                t_first = t_cb - n / sr
            frames = decoder.feed(block)
            peak_hold = max(decoder.peak, peak_hold * 0.9)
            level = 20 * math.log10(peak_hold) if peak_hold > 1e-6 else -120.0
            for fr in frames:
                if fr.length_samples:
                    lengths.append(fr.length_samples)
                drops.append(fr.drop_frame)
                rate = self.forced_rate
                if rate is None:
                    if len(lengths) < 10:
                        continue  # erst messen, dann die Uhr führen
                    measured = rate_from_measurement(sr / statistics.median(lengths),
                                                     2 * sum(drops) > len(drops))
                    # Die Bildrate wechselt erst, wenn 15 Bilder in Folge dafür sprechen.
                    # Ein einzelnes gestörtes Bild darf die Uhr nicht umstellen.
                    if detected is None:
                        detected = measured
                    elif measured != detected:
                        streak += 1
                        if streak >= 15:
                            detected, streak = measured, 0
                    else:
                        streak = 0
                    rate = detected
                if fr.frames >= rate.base:
                    continue      # passt nicht zur eingestellten Bildrate
                number = parts_to_frames(fr.hours, fr.minutes, fr.seconds, fr.frames, rate)
                t_end = t_first + (fr.end_sample - pos) / sr
                # Am Ende des LTC-Frames beginnt das nächste Bild
                self.clock.observe(t_end, number + 1, rate)
                self._status["tc"] = fr.text
                self._status["rate"] = rate.key
            pos += n
            self._status["level_db"] = round(level, 1)

    # ---- Status -----------------------------------------------------------
    def _set(self, **kw) -> None:
        with self._lock:
            self._status.update(kw)

    def status(self) -> dict:
        with self._lock:
            return dict(self._status)
