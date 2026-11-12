"""Erzeugt ISO-Testclips mit eingebettetem und eingeblendetem Timecode (für den Import-Test im Schnittprogramm).

    python probelauf/iso_clips.py probelauf/media --start 09:59:30:00 --sekunden 220 --kameras 4
"""
import argparse
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from edlelch.timecode import RATES, frames_to_tc, tc_to_frames

W, H = 1280, 720
COLORS = [(38, 70, 110), (40, 100, 70), (120, 80, 30), (100, 45, 90), (60, 60, 60), (110, 50, 50)]


def font(size):
    for name in ("/System/Library/Fonts/Menlo.ttc", "/System/Library/Fonts/Supplemental/Courier New Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ordner", type=Path)
    ap.add_argument("--start", default="09:59:30:00")
    ap.add_argument("--sekunden", type=float, default=220)
    ap.add_argument("--kameras", type=int, default=4)
    ap.add_argument("--rate", default="25")
    args = ap.parse_args()
    rate = RATES[args.rate]
    start = tc_to_frames(args.start, rate)
    count = int(args.sekunden * rate.fps)
    args.ordner.mkdir(parents=True, exist_ok=True)
    big = font(150)
    glyphs = {}
    for ch in "0123456789:;":
        img = Image.new("RGB", (96, 170), (0, 0, 0))
        ImageDraw.Draw(img).text((4, 0), ch, font=big, fill=(255, 255, 255))
        glyphs[ch] = np.asarray(img)
    for cam in range(1, args.kameras + 1):
        base = Image.new("RGB", (W, H), COLORS[(cam - 1) % len(COLORS)])
        d = ImageDraw.Draw(base)
        d.text((60, 40), f"KAMERA {cam}", font=font(110), fill=(255, 255, 255))
        d.text((60, 190), f"ISO-Testclip, Reel CAM{cam}, Timecode der Aufnahme:", font=font(34), fill=(220, 220, 220))
        d.rectangle((50, 260, W - 50, 470), fill=(0, 0, 0))
        background = np.asarray(base).copy()
        out = args.ordner / f"CAM{cam}_ISO.mov"
        fps = f"{rate.base * 1000}/1001" if rate.ntsc else str(rate.base)
        ff = subprocess.Popen([
            "ffmpeg", "-loglevel", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", fps, "-i", "-",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-g", str(rate.base), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k",
            "-timecode", frames_to_tc(start, rate), "-metadata:s:v:0", f"reel_name=CAM{cam}", str(out)],
            stdin=subprocess.PIPE)
        for n in range(count):
            frame = background.copy()
            x = 70
            for ch in frames_to_tc(start + n, rate):
                g = glyphs[ch]
                frame[280:280 + g.shape[0], x:x + g.shape[1]] = g
                x += 100
            # wandernder Balken: macht einzelne Bilder unterscheidbar
            bx = 50 + (n * 8) % (W - 140)
            frame[520:600, bx:bx + 40] = (255, 255, 255)
            ff.stdin.write(frame.tobytes())
        ff.stdin.close()
        ff.wait()
        print(out.name, "fertig", flush=True)


if __name__ == "__main__":
    main()
