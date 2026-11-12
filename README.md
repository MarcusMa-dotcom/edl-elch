# EDL-Elch

Protokolliert während einer Live-Produktion jeden Schnitt des Bildmischers und die Marker der Redaktion
gegen den LTC-Timecode und gibt daraus Schnittlisten für Premiere, Avid, Resolve und Final Cut aus.

- **Timecode:** LTC über einen Audio-Eingang, zum Beispiel einer Focusrite
- **Programmsignal:** TSL UMD Tally (V3.1, V4.0, V5.0), Blackmagic ATEM oder von Hand
- **Offsets:** je Kamera in Frames und global, auch nach der Aufnahme änderbar
- **Blenden und DVE:** zwei rote Kameras werden zur weichen Blende, mehr als zwei zum Hinweis-Marker
- **Marker:** fünf Typen, per Tastatur, Klick oder Stream Deck
- **Export:** EDL (CMX 3600), FCP-7-XML, FCPXML, ALE, Marker-Listen, CSV

Die ausführliche Anleitung steht im Handbuch: **[docs/EDL-Elch-Handbuch.pdf](docs/EDL-Elch-Handbuch.pdf)**
(Aufbau, Bedienung, Funktionsweise, Import in Premiere, Resolve, Avid und Final Cut, Fehlersuche).

## Mac-App

Fertig gebaut für Macs mit Apple-Chip: **[release/EDL-Elch-macOS-arm64.zip](release/EDL-Elch-macOS-arm64.zip)**.
Python und alle Bibliotheken sind enthalten.

1. ZIP entpacken, `EDL-Elch.app` nach „Programme“ ziehen.
2. Die App ist nicht bei Apple signiert. Beim ersten Start unter Systemeinstellungen > Datenschutz & Sicherheit
   auf „Dennoch öffnen“ gehen, oder im Terminal:

```bash
xattr -dr com.apple.quarantine /Applications/EDL-Elch.app
```

3. Die Frage nach dem Mikrofon erlauben. Darüber kommt der LTC.

## Aus dem Quelltext

Voraussetzung: Python 3.10 oder neuer.

```bash
./start.sh
```

Öffnet das Fenster. Dieselbe Oberfläche liegt unter `http://127.0.0.1:8765/`.

| Aufruf | Wirkung |
| --- | --- |
| `./start.sh --headless` | nur Web-Oberfläche, kein Fenster |
| `./start.sh --host 0.0.0.0` | Oberfläche im Netzwerk erreichbar. Es gibt keine Anmeldung, also nur im Produktionsnetz. |
| `./start.sh --no-audio` | Soundkarte nicht öffnen, Rechnerzeit statt LTC |
| `./start.sh --data-dir <Ordner>` | Ablage der Datenbank und der Exporte, Standard `~/Documents/EDL-Elch` |

Die App baut `packaging/build_mac.sh`, das Handbuch `docs/build_pdf.sh`.

## Inhalt des Repositorys

| Ordner | Inhalt |
| --- | --- |
| `edlelch/` | Programm: LTC-Decoder, Master-Clock, Quellen, Engine, Export, Oberfläche, Simulator |
| `tests/` | automatische Tests, Aufruf `.venv/bin/python -m pytest` |
| `docs/` | Handbuch als PDF, Quelle `handbuch.html`, Bilder |
| `release/` | gebaute Mac-App |
| `packaging/` | Bauanleitung für die Mac-App (PyInstaller) |
| `probelauf/` | Probelauf mit simuliertem LTC und Mischer, ISO-Testclips, Beispiel-Exporte |

## Probelauf und Testmaterial

`edlelch/sim.py` spielt LTC auf einen Audio-Ausgang und sendet TSL-Tally wie ein Bildmischer. Am Ende vergleicht es
den Schnittplan bildgenau mit dem Protokoll. Einzelheiten im Handbuch, Abschnitt 9.

```bash
probelauf/probelauf.sh laufD udp auto --dauer 180 --aussetzer 3 --seed 1 --dve --mithoeren VB-Cable
```

- `probelauf/media/`: vier ISO-Testclips mit eingebettetem und eingeblendetem Timecode ab 09:59:30:00
- `probelauf/exports/`: alle Exportdateien des Probelaufs D samt Schnittplan, passend zu den Testclips

## Stand

- Geprüft: 57 automatische Tests; Probeläufe mit simuliertem LTC und TSL bildgenau; Import der FCP-7-XML in
  Premiere Pro 2027 mit Schnitten, Kamera-Offsets, Blenden und Markern.
- Noch nicht geprüft: echte Hardware (Focusrite, TSL von einem echten Mischer, ATEM), Import in Resolve, Avid und
  Final Cut, Import der EDL in Premiere.
- Blenden und DVE erkennt bisher nur die TSL-Quelle.
- Noch nicht gebaut: Tally über Schaltkontakte (GPIO, Arduino), systemweite Tastenkürzel, Multicam-Clip in der XML, AAF.

## Verwendete Bibliotheken

| Bibliothek | Zweck | Lizenz |
| --- | --- | --- |
| [tallytapir](https://github.com/MarcusMa-dotcom/tally-tapir-lib) | TSL UMD empfangen und senden | MIT |
| [bmdwire](https://github.com/lucas-romanenko/bmdwire) (atemwire) | Blackmagic ATEM | LGPL-3.0 |
| numpy, sounddevice (PortAudio) | LTC lesen | BSD, MIT |
| FastAPI, uvicorn, websockets | Schnittstelle und Oberfläche | MIT, BSD |
| pywebview | Fenster der App | BSD |
