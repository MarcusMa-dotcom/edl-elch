"""LTC-Testsignal erzeugen (für Tests und zum Ausprobieren ohne Timecode-Generator).

Aufruf:  python -m edlelch.ltc.generator test.wav --start 10:00:00:00 --sekunden 60
"""
from __future__ import annotations

import argparse
import wave

import numpy as np

from ..timecode import RATES, Rate, frames_to_parts, tc_to_frames

SYNC_BITS = [0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 1]


def frame_bits(frame_number: int, rate: Rate) -> list[int]:
    h, m, s, f = frames_to_parts(frame_number, rate)
    bits = [0] * 80

    def put(start: int, width: int, value: int) -> None:
        for k in range(width):
            bits[start + k] = (value >> k) & 1

    put(0, 4, f % 10); put(8, 2, f // 10)
    put(16, 4, s % 10); put(24, 3, s // 10)
    put(32, 4, m % 10); put(40, 3, m // 10)
    put(48, 4, h % 10); put(56, 2, h // 10)
    bits[10] = 1 if rate.drop else 0
    bits[64:80] = SYNC_BITS
    return bits


def generate(start_frame: int, count: int, rate: Rate, samplerate: int = 48000,
             amplitude: float = 0.5, speed: float = 1.0, mutate=None) -> np.ndarray:
    """count LTC-Frames ab start_frame als float32-Signal. speed != 1 simuliert
    eine leicht abweichende Soundkarten-Clock. mutate(n, bits) darf die 80 Bit
    des n-ten Frames verändern (für Tests mit gestörten Bildern)."""
    bit_len = samplerate / (rate.fps * speed * 80.0)
    edges: list[float] = []
    t = 0.0
    for n in range(count):
        bits = frame_bits(start_frame + n, rate)
        if mutate is not None:
            mutate(n, bits)
        for bit in bits:
            edges.append(t)
            if bit:
                edges.append(t + bit_len / 2.0)
            t += bit_len
    edges.append(t)
    total = int(np.ceil(t))
    k = np.searchsorted(np.asarray(edges), np.arange(total), side="right")
    return (np.where(k % 2 == 1, amplitude, -amplitude)).astype(np.float32)


def main() -> None:
    ap = argparse.ArgumentParser(description="LTC-Testsignal als WAV schreiben")
    ap.add_argument("datei")
    ap.add_argument("--start", default="10:00:00:00")
    ap.add_argument("--sekunden", type=float, default=60.0)
    ap.add_argument("--rate", default="25", choices=sorted(RATES))
    ap.add_argument("--samplerate", type=int, default=48000)
    args = ap.parse_args()
    rate = RATES[args.rate]
    sig = generate(tc_to_frames(args.start, rate), int(args.sekunden * rate.fps), rate, args.samplerate)
    with wave.open(args.datei, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(args.samplerate)
        w.writeframes((sig * 32767).astype("<i2").tobytes())
    print(f"{args.datei}: {len(sig) / args.samplerate:.1f} s LTC ab {args.start}, {rate.label}")


if __name__ == "__main__":
    main()
