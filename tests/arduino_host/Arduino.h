// Ersatz für die Arduino-Umgebung, damit der Sketch auf dem Rechner übersetzt und geprüft
// werden kann (tests/test_gpio.py). Bildet nur nach, was edlelch_gpio.ino benutzt.
#pragma once
#include <cstdint>
#include <cstdio>
#include <deque>
#include <string>

#define HIGH 1
#define LOW 0
#define INPUT 0
#define OUTPUT 1
#define INPUT_PULLUP 2
#define LED_BUILTIN 13
#define F(x) x

extern unsigned long host_now;          // simulierte Zeit in Millisekunden
extern int host_pins[64];               // Pegel an den Pins
extern int host_modes[64];

inline unsigned long millis() { return host_now; }
inline void delay(unsigned long ms) { host_now += ms; }
inline void pinMode(uint8_t pin, int mode) { host_modes[pin] = mode; if (mode == INPUT_PULLUP) host_pins[pin] = HIGH; }
inline int digitalRead(uint8_t pin) { return host_pins[pin]; }
inline void digitalWrite(uint8_t pin, int value) { host_pins[pin] = value; }

struct HostSerial {
  std::string line;
  std::deque<char> rx;
  unsigned long baud = 0;
  void begin(unsigned long b) { baud = b; }
  void put(char c) {
    if (c == '\n') { std::printf("%lu %s\n", host_now, line.c_str()); line.clear(); }
    else line.push_back(c);
  }
  void print(const char *s) { while (*s) put(*s++); }
  void print(char c) { put(c); }
  void print(int v) { print(std::to_string(v).c_str()); }
  int available() { return (int)rx.size(); }
  int read() { if (rx.empty()) return -1; char c = rx.front(); rx.pop_front(); return c; }
};
extern HostSerial Serial;
