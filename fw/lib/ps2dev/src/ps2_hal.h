// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <cstdint>

// Hardware abstraction for the PS/2 device core. The library depends only on
// this interface, so the whole protocol logic can be unit-tested on a host PC
// against a simulated PS/2 host (see fw/test/). The ESP8266 implementation is
// ps2_hal_esp8266.h.
//
// Pin semantics (PS/2 lines are open-drain, pulled up by the host):
//  - initPin(pin)   : configure the pin as a released open-drain line
//  - driveLow(pin)  : actively pull the line down
//  - release(pin)   : stop driving; the pull-up takes the line high
//  - read(pin)      : sample the line (1 = high / released)

namespace ps2 {

class Ps2Hal {
 public:
  virtual ~Ps2Hal() = default;
  virtual void initPin(int pin) = 0;
  virtual void driveLow(int pin) = 0;
  virtual void release(int pin) = 0;
  virtual int read(int pin) = 0;           // 0 low, 1 high
  virtual void delayUs(uint32_t us) = 0;   // busy wait, must not yield
  virtual uint32_t nowUs() = 0;            // free-running us counter (wraps)
  // Short critical section around one bit-banged frame (~1 ms).
  virtual void criticalEnter() = 0;
  virtual void criticalExit() = 0;
};

}  // namespace ps2
