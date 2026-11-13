"""Final Cut Pro X: die FCPXML-Exporte gegen Apples eigene Formatbeschreibung (DTD) prüfen.

Die DTD liegt in Final Cut Pro, Motion und Compressor. Ohne eines dieser Programme entfällt der Test.
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from edlelch import export
from edlelch.store import DEFAULT_CONFIG, PROGRAM_INPUT, Event
from edlelch.timecode import RATES, tc_to_frames
from edlelch.timeline import build_timeline

DTD = next((p for app in ("Final Cut Pro", "Motion", "Compressor")
            for p in [Path(f"/Applications/{app}.app/Contents/Frameworks/Interchange.framework/Versions/A/Resources/FCPXMLv1_9.dtd")]
            if p.exists()), None)
needs_dtd = pytest.mark.skipif(DTD is None or shutil.which("xmllint") is None,
                               reason="Apples FCPXML-DTD (Final Cut, Motion oder Compressor) oder xmllint fehlt")


def timeline(rate="25", **config):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["cameras"] = cfg["cameras"][:4]
    cfg["cameras"][1]["offset"] = -2
    cfg["cameras"][2]["offset"] = 1
    cfg["cameras"][2]["clip"] = "CAM3 ISO & Totale.mov"
    cfg.update(config)
    t0 = tc_to_frames("10:00:00:00", RATES[rate])

    def ev(i, kind, frames, **kw):
        return Event(i, 1, kind, t0 + frames, rate, "locked", 0.0, frac=0.6, **kw)

    events = [ev(1, "start", 0, input=1), ev(2, "cut", 100, input=2), ev(3, "marker", 120, marker=0, note="gut & schön"),
              ev(4, "cut", 250, input=3), ev(5, "mixend", 262, input=3), ev(6, "dve", 300, note="Kameras 1, 2, 3"),
              ev(7, "dveend", 340), ev(8, "cut", 400, input=PROGRAM_INPUT), ev(9, "cut", 450, input=1), ev(10, "stop", 500),
              ev(11, "start", 2000, input=4), ev(12, "stop", 2100)]        # zweite Aufnahme: Lücke in der Sequenz
    return build_timeline(events, cfg)


def validate(text: str, tmp_path: Path) -> str:
    path = tmp_path / "probe.fcpxml"
    path.write_text(text, encoding="utf-8")
    r = subprocess.run(["xmllint", "--noout", "--dtdvalid", str(DTD), str(path)], capture_output=True, text=True)
    return r.stderr.strip()


PROGRAM = {"enabled": True, "name": "Programm", "reel": "PGM", "clip": "PGM.mov", "offset": 1}


@needs_dtd
@pytest.mark.parametrize("multicam", [False, True])
@pytest.mark.parametrize("rate,config", [("25", {}), ("25", {"record_fps": "50", "program": PROGRAM}),
                                         ("29.97df", {"program": PROGRAM}), ("29.97", {"record_fps": "59.94"}),
                                         ("23.976", {}), ("30", {"record_fps": "60"})])
def test_fcpxml_is_valid_for_final_cut_pro_x(rate, config, multicam, tmp_path):
    tl = timeline(rate, **config)
    assert len(tl.clips) >= 5 and any(c.transition for c in tl.clips)
    assert validate(export.render("fcpxml", "Show & Probe", tl, multicam)[1], tmp_path) == ""


@needs_dtd
def test_the_check_notices_a_broken_file(tmp_path):
    text = export.render("fcpxml", "Show", timeline(), True)[1]
    assert "mc-source" in validate(text.replace('srcEnable="all"', 'srcEnable="alles"'), tmp_path)
