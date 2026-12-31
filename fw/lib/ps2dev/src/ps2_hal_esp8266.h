// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <Arduino.h>
#include "ps2_hal.h"

namespace ps2 {

// ESP8266 implementation. The output latch of a PS/2 pin is kept LOW and only
// the output-enable bit is toggled (same technique as the core's software
// I2C), so the pin can never drive the line high and switching is a single
// register write. GPIO16 has no such register and falls back to pinMode().
class Ps2HalEsp8266 : public Ps2Hal {
 public:
  void initPin(int pin) override {
    pinMode(pin, INPUT);  // released; the pull-ups sit on the level shifter
    digitalWrite(pin, LOW);
  }
  void driveLow(int pin) override {
    if (pin < 16) GPES = (1u << pin);
    else pinMode(pin, OUTPUT);
  }
  void release(int pin) override {
    if (pin < 16) GPEC = (1u << pin);
    else pinMode(pin, INPUT);
  }
  int read(int pin) override { return pin < 16 ? (int)((GPI >> pin) & 1u) : digitalRead(pin); }
  void delayUs(uint32_t us) override { delayMicroseconds(us); }
  uint32_t nowUs() override { return micros(); }
  void criticalEnter() override { savedPs_ = xt_rsil(15); }
  void criticalExit() override { xt_wsr_ps(savedPs_); }

 private:
  uint32_t savedPs_ = 0;
};

}  // namespace ps2
