/*
  EDL-Elch GPIO: Tally-Kontakte lesen und über USB an EDL-Elch melden.

  Anschluss
    Jeder Tally-Kontakt des Bildmischers schaltet einen Eingang gegen GND.
    Eingang 1 liegt am ersten Pin der Liste PINS, Eingang 2 am zweiten und so weiter.
    Die Eingänge haben den internen Pull-up-Widerstand: offen = aus, gegen GND = auf Sendung.
    Nur potentialfreie Kontakte oder Open-Collector-Ausgänge direkt anschließen.
    Führt der Tally-Ausgang eine Spannung (zum Beispiel 12 oder 24 Volt), gehört ein
    Optokoppler oder Relais dazwischen, sonst wird der Arduino zerstört.

  Protokoll (115200 Baud, 8N1, Textzeilen)
    EDLELCH GPIO 1 8     Begrüßung: Protokollversion 1, Zahl der Eingänge
    T 01000000           Stand aller Eingänge, erstes Zeichen = Eingang 1, 1 = auf Sendung
    Jede Änderung wird sofort gemeldet. Ohne Änderung wiederholt der Arduino den Stand
    einmal pro Sekunde als Lebenszeichen. Auf ein "?" antwortet er mit Begrüßung und Stand.

  Passt für Uno, Nano, Leonardo, Micro und Mega. Für kurze Laufzeiten eignen sich Boards
  mit eigenem USB (Leonardo, Micro) oder der Uno R3. Billige Nachbauten mit FTDI-Chip
  sammeln Daten bis zu 16 ms, bevor sie sie weitergeben.
*/

// ---- Einstellungen ---------------------------------------------------------
const uint8_t PINS[] = {2, 3, 4, 5, 6, 7, 8, 9};   // Eingang 1 bis 8
const bool ACTIVE_LOW = true;                      // true: Kontakt gegen GND bedeutet "auf Sendung"
const unsigned long DEBOUNCE_MS = 5;               // Sperrzeit nach einer Änderung (Kontaktprellen)
const unsigned long HEARTBEAT_MS = 1000;           // Lebenszeichen ohne Änderung
const unsigned long BAUD = 115200;
// ----------------------------------------------------------------------------

const uint8_t COUNT = sizeof(PINS) / sizeof(PINS[0]);
bool state[COUNT];                  // gemeldeter Stand je Eingang
unsigned long changedAt[COUNT];     // wann sich der Eingang zuletzt geändert hat
unsigned long lastSent = 0;

bool readInput(uint8_t i) {
  return (digitalRead(PINS[i]) == LOW) == ACTIVE_LOW;
}

void sendHello() {
  Serial.print(F("EDLELCH GPIO 1 "));
  Serial.print(COUNT);
  Serial.print('\n');
}

void sendState(unsigned long now) {
  char line[COUNT + 4];
  line[0] = 'T';
  line[1] = ' ';
  bool any = false;
  for (uint8_t i = 0; i < COUNT; i++) {
    line[i + 2] = state[i] ? '1' : '0';
    any = any || state[i];
  }
  line[COUNT + 2] = '\n';
  line[COUNT + 3] = 0;
  Serial.print(line);               // die ganze Zeile in einem Stück
  digitalWrite(LED_BUILTIN, any ? HIGH : LOW);   // LED leuchtet, solange ein Kontakt geschlossen ist
  lastSent = now;
}

void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
  for (uint8_t i = 0; i < COUNT; i++) {
    pinMode(PINS[i], ACTIVE_LOW ? INPUT_PULLUP : INPUT);
  }
  Serial.begin(BAUD);
  delay(20);                        // Pull-ups einschwingen lassen
  unsigned long now = millis();
  for (uint8_t i = 0; i < COUNT; i++) {
    state[i] = readInput(i);
    changedAt[i] = now - DEBOUNCE_MS;
  }
  sendHello();
  sendState(now);
}

void loop() {
  unsigned long now = millis();
  bool changed = false;
  for (uint8_t i = 0; i < COUNT; i++) {
    bool value = readInput(i);
    // Eine Änderung wird sofort übernommen und gemeldet. Danach bleibt der Eingang für
    // DEBOUNCE_MS gesperrt, damit das Prellen des Kontakts keine weiteren Meldungen auslöst.
    if (value != state[i] && now - changedAt[i] >= DEBOUNCE_MS) {
      state[i] = value;
      changedAt[i] = now;
      changed = true;
    }
  }
  if (changed || now - lastSent >= HEARTBEAT_MS) {
    sendState(now);
  }
  while (Serial.available() > 0) {
    if (Serial.read() == '?') {
      sendHello();
      sendState(now);
    }
  }
}
