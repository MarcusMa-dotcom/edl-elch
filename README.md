# EDL-Elch

Protokolliert während einer Live-Produktion jeden Schnitt des Bildmischers und die Marker der Redaktion
gegen den LTC-Timecode und gibt daraus Schnittlisten für Premiere, Avid, Resolve und Final Cut aus.

- **Timecode:** LTC über einen Audio-Eingang, zum Beispiel einer Focusrite
- **Programmsignal:** TSL UMD Tally (V3.1, V4.0, V5.0), Tally-Kontakte über einen Arduino (GPIO), Blackmagic ATEM oder von Hand
- **Kameras:** 1 bis 99, jede mit eigener Tally-Nummer, falls sie am Mischer auf einem anderen Eingang liegt
- **Rückfall auf das Programm:** wahlweise Schnitt auf die Programm-Aufzeichnung, solange keine Kamera auf Sendung ist
- **Timecode-Sprünge:** große Warnung, der Clip wird an der Sprungstelle geteilt, nichts geht verloren. Export nach
  Abschnitt oder Timecode-Bereich, mit Hinweis auf rückwärts laufenden oder doppelten Timecode
- **ATEM finden:** Blackmagic-Bildmischer über Bonjour suchen statt die IP-Adresse einzutippen
- **Offsets:** je Kamera in Frames und global, auch nach der Aufnahme änderbar
- **Blenden und DVE:** zwei rote Kameras werden zur weichen Blende, mehr als zwei zum Hinweis-Marker
- **Marker:** fünf Typen, per Klick, Stream Deck oder Tastatur. Die Tasten lassen sich frei festlegen, indem man sie einmal drückt
- **50p und 60p:** Nehmen die Kameras mit doppelter Bildrate auf (50p bei 25er Timecode), rechnet EDL-Elch jeden Schnitt auf das einzelne Bild um
- **Web-App mit Rollen:** Redakteure setzen Marker und schreiben Notizen im Browser, Admins steuern alles. Anmeldung mit gehashten Passwörtern
- **Protokoll:** ausführliche Mitschrift aller Vorgänge, als ZIP herunterladbar
- **Sessions:** anlegen, wieder öffnen, als Datei sichern und laden, löschen mit Papierkorb. Jeder Wechsel wird bestätigt
- **Absturzsicher:** jedes Ereignis wird sofort gespeichert, nach einem Absturz ist die Aufnahme bis dahin vollständig
- **Export:** EDL (CMX 3600), FCP-7-XML, FCPXML, ALE, Marker-Listen, CSV. Die XML-Dateien wahlweise als Multicam-Sequenz,
  in der sich die Kamera an jedem Schnitt umschalten lässt

Die ausführliche Anleitung steht im Handbuch: **[docs/EDL-Elch-Handbuch.pdf](docs/EDL-Elch-Handbuch.pdf)**
(Aufbau, Bedienung, Funktionsweise, Import in Premiere, Resolve, Avid und Final Cut, Fehlersuche).

## Mac-App

Fertig gebaut für Macs mit Apple-Chip: **[release/EDL-Elch-macOS-arm64.dmg](release/EDL-Elch-macOS-arm64.dmg)**,
daneben dieselbe App als ZIP. Python und alle Bibliotheken sind enthalten.

1. DMG öffnen, `EDL-Elch` auf „Programme“ ziehen.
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
| `./start.sh --headless` | nur Web-App, kein Fenster |
| `./start.sh --host 0.0.0.0` | auch aus dem Netzwerk erreichbar, dort nur nach Anmeldung. Ohne Angabe gilt der Schalter unter „Einstellungen“. |
| `./start.sh --no-audio` | Soundkarte nicht öffnen, Rechnerzeit statt LTC |
| `./start.sh --data-dir <Ordner>` | Ablage der Datenbank und der Exporte, Standard `~/Documents/EDL-Elch` |

Die App baut `packaging/build_mac.sh`, das Handbuch `docs/build_pdf.sh`.

## Inhalt des Repositorys

| Ordner | Inhalt |
| --- | --- |
| `edlelch/` | Programm: LTC-Decoder, Master-Clock, Quellen, Engine, Export, Oberfläche, Simulator |
| `arduino/edlelch_gpio/` | Sketch für den Arduino, der die Tally-Kontakte liest |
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
- `probelauf/exports/`: alle Exportdateien des Probelaufs D samt Schnittplan, passend zu den Testclips, dazu die
  Multicam-Fassungen `…_Multicam.xml` und `…_Multicam.fcpxml`

## Web-App, Nutzer und Rollen

Die Oberfläche ist eine Web-App (Flask). Am Rechner selbst gilt ohne Anmeldung die Rolle Admin, von anderen Geräten geht
nichts ohne Anmeldung. Nutzer legt ein Admin unter „Einstellungen“ an:

| Rolle | Darf |
| --- | --- |
| Redakteur | Marker setzen, Markertypen benennen, Notizen an Marker schreiben (Redaktionsansicht `/redaktion`) |
| Admin | alles |

Passwörter werden nur als Hash gespeichert (PBKDF2-SHA256, eigenes Salz). Der Zugriff für andere Geräte und die Steuerung
über HTTP-Adressen (Stream Deck) lassen sich unter „Einstellungen“ getrennt an- und abschalten. Die Verbindung ist nicht
verschlüsselt, also nur im eigenen Produktionsnetz verwenden. Einzelheiten im Handbuch, Kapitel 12 und 13.

## Tally-Kontakte über Arduino

Für Mischer ohne TSL. Den Sketch `arduino/edlelch_gpio/edlelch_gpio.ino` auf einen Uno, Nano, Leonardo, Micro oder Mega spielen.
Jeder Tally-Kontakt schaltet einen Pin gegen GND: Pin 2 ist Eingang 1, Pin 3 Eingang 2 und so weiter bis Pin 9.
In EDL-Elch als Quelle „Tally-Kontakte über Arduino (GPIO)“ wählen. Nur potentialfreie Kontakte direkt anschließen,
bei Tally mit Spannung einen Optokoppler dazwischen. Einzelheiten im Handbuch, Abschnitt 3.1.

## Stand

- Geprüft: 142 automatische Tests (13 davon brauchen Apples FCPXML-DTD aus Final Cut oder Motion), darunter die Rechte beider Rollen an jeder Adresse der Schnittstelle; Probelauf mit
  Aufnahmeformat 50p auf das einzelne Bild genau; Probeläufe mit simuliertem LTC und TSL bildgenau; Import der FCP-7-XML in
  Premiere Pro 2027 mit Schnitten, Kamera-Offsets, Blenden und Markern, als normale Sequenz und als Multicam-Sequenz
  (Winkel, aktive Kamera, Offsets, Umschalten, Blende); FCPXML für Final Cut Pro X gegen Apples Formatbeschreibung (DTD 1.9); harter Abbruch der gebauten App mitten in der
  Aufnahme ohne Verlust; Arduino-Sketch auf dem Rechner übersetzt und mit prellenden Kontakten geprüft.
- Noch nicht geprüft: echte Hardware (Focusrite, TSL von einem echten Mischer, ATEM, Arduino), Import in Resolve, Avid und
  Final Cut selbst (nur das Format ist geprüft), Import der EDL in Premiere, Rückfall auf das Programm an einem echten Mischer, 50p mit echten Aufnahmen und im Schnittprogramm, Zugriff auf die Web-App von einem
  zweiten Gerät.
- Blenden und DVE erkennen die Quellen TSL und GPIO, der ATEM noch nicht.
- Die Tasten für Marker und Aufnahme wirken nur, solange das Fenster im Vordergrund ist.
- Noch nicht gebaut: Tally direkt an den GPIO-Pins eines Raspberry Pi, systemweite Tastenkürzel, Gruppenclip für Avid (AAF).

## Hersteller und Lizenz

EDL-Elch ist proprietäre Software der MCS TEAM GmbH. © 2026 MCS TEAM GmbH, alle Rechte vorbehalten. Nutzung,
Vervielfältigung, Veränderung und Weitergabe nur mit schriftlicher Zustimmung des Herstellers, siehe [LICENSE](LICENSE).

## Verwendete Bibliotheken

| Bibliothek | Zweck | Lizenz |
| --- | --- | --- |
| [tallytapir](https://github.com/MarcusMa-dotcom/tally-tapir-lib) | TSL UMD empfangen und senden | MIT |
| [bmdwire](https://github.com/lucas-romanenko/bmdwire) (atemwire) | Blackmagic ATEM | LGPL-3.0 |
| [pyserial](https://github.com/pyserial/pyserial) | Arduino am USB-Anschluss lesen | BSD |
| [zeroconf](https://github.com/python-zeroconf/python-zeroconf) | ATEM-Mischer über Bonjour finden | LGPL-2.1 |
| numpy, sounddevice (PortAudio) | LTC lesen | BSD, MIT |
| Flask, Werkzeug, Waitress | Web-App, Anmeldung, Passwort-Hashes | BSD, ZPL 2.1 |
| pywebview | Fenster der App | BSD |
