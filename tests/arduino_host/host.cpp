// Lässt den Arduino-Sketch auf dem Rechner laufen. Liest ein Drehbuch von der Standardeingabe:
//   <ms> pin <Pin> <0|1>     Pegel an einem Pin ändern
//   <ms> rx <Zeichen>        Zeichen an den Arduino senden
//   <ms> end                 Lauf beenden
// und gibt jede Zeile, die der Sketch sendet, mit der Sendezeit aus.
#include "Arduino.h"
#include <iostream>
#include <sstream>
#include <vector>

unsigned long host_now = 0;
int host_pins[64];
int host_modes[64];
HostSerial Serial;

#include "../../arduino/edlelch_gpio/edlelch_gpio.ino"

struct Step { unsigned long at; std::string what; int pin; int value; char ch; };

int main() {
  std::vector<Step> steps;
  std::string row;
  while (std::getline(std::cin, row)) {
    std::istringstream in(row);
    Step s{0, "", 0, 0, 0};
    if (!(in >> s.at >> s.what)) continue;
    if (s.what == "pin") in >> s.pin >> s.value;
    if (s.what == "rx") in >> s.ch;
    steps.push_back(s);
  }
  setup();
  size_t next = 0;
  while (next < steps.size()) {
    while (next < steps.size() && steps[next].at <= host_now) {
      const Step &s = steps[next++];
      if (s.what == "pin") host_pins[s.pin] = s.value;
      else if (s.what == "rx") Serial.rx.push_back(s.ch);
      else if (s.what == "end") return 0;
    }
    loop();
    host_now += 1;
  }
  return 0;
}
