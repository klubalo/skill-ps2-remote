// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <cstdint>
#include "ps2_device.h"

namespace ps2 {

// PS/2 mouse device. Standard 3-button mouse until the host probes the
// extension knocks: 200/100/80 + F2 -> ID 03 (wheel), then
// 200/200/80 + F2 -> ID 04 (wheel + buttons 4/5).
//
// Motion is accumulated and sent at the host's sample rate, split into
// packets of at most +-127 counts (so the 9th sign bit never matters, which
// keeps sloppy hosts/converters happy) and +-7 wheel steps; nothing is
// clamped away and no overflow bit is ever set.
class Ps2Mouse {
 public:
  enum class Button : uint8_t { Left = 0, Right = 1, Middle = 2, Btn4 = 3, Btn5 = 4 };

  Ps2Mouse(Ps2Hal& hal, int clkPin, int dataPin) : dev_(hal, clkPin, dataPin) {}

  // Releases the lines and sends BAT (AA 00) after batDelayMs.
  void begin(uint32_t batDelayMs);
  bool poll();
  void hostPowerOn(uint32_t batDelayMs);
  void hostPowerOff();

  // PS/2 convention: dx > 0 right, dy > 0 UP, wheel > 0 = scroll up (away
  // from the user). False when the host has not enabled reporting.
  bool move(int32_t dx, int32_t dy, int32_t wheel);
  // Every button state is reported at least once, even if the next change
  // follows immediately. False when reporting is not enabled.
  bool setButton(Button b, bool down);

  // Host accepts movement data (stream mode with reporting on, or remote).
  bool reporting() const { return dev_.enabled() && !batPending_ && (mode_ == Mode::Remote || dataReporting_); }
  // Nothing left to report and all packets are on the wire.
  bool idle() const { return !hasPending() && dev_.idle() && !batPending_; }

  bool dataReportingEnabled() const { return dataReporting_; }
  bool hasWheel() const { return hasWheel_; }
  bool has45() const { return has45_; }
  uint8_t sampleRate() const { return sampleRate_; }
  uint8_t resolution() const { return resolution_; }
  uint8_t deviceId() const { return deviceId_; }
  const char* modeName() const;
  bool batPending() const { return batPending_; }
  Ps2Device& device() { return dev_; }
  const Ps2Device& device() const { return dev_; }
  void setResetBatDelayMs(uint32_t ms) { resetBatDelayMs_ = ms; }

 private:
  enum class Mode : uint8_t { Stream, Remote, Wrap };

  static void hostHandler(void* ctx, uint8_t byte, Ps2Device& dev);
  void onHostByte(uint8_t cmd);
  void onCommand(uint8_t cmd);
  void resetState(bool keepIdentity);
  // Extension knocks: 200/100/80 = wheel (ID 3), then 200/200/80 = buttons 4/5
  // (ID 4). Like a real mouse the ID changes as soon as the rates arrive, so a
  // host may send both knocks back to back and query with a single F2.
  void checkKnock();
  void clearMotion();
  void scheduleBat(uint32_t delayMs);
  bool hasPending() const { return accX_ || accY_ || accZ_ || buttons_ != reportedButtons_; }
  // Builds one packet from the accumulators and removes what it carries.
  Packet takePacket();
  int32_t scaled(int32_t v) const;
  void updateHold() { dev_.setHold(batPending_ || pendingCmd_ >= 0); }

  Ps2Device dev_;

  Mode mode_ = Mode::Stream;
  Mode prevMode_ = Mode::Stream;
  bool dataReporting_ = false;
  uint8_t sampleRate_ = 100;
  uint8_t resolution_ = 2;  // 0:1, 1:2, 2:4, 3:8 counts/mm
  bool scale21_ = false;
  uint8_t lastRates_[3] = {0, 0, 0};
  bool hasWheel_ = false;
  bool has45_ = false;
  uint8_t deviceId_ = 0x00;
  int pendingCmd_ = -1;  // F3 / E8 awaiting its parameter byte

  int32_t accX_ = 0, accY_ = 0, accZ_ = 0;  // PS/2 sign convention
  uint8_t buttons_ = 0;                     // bit0 L, bit1 R, bit2 M, bit3 B4, bit4 B5
  uint8_t reportedButtons_ = 0;
  uint32_t lastReportUs_ = 0;

  bool batPending_ = false;
  uint32_t batDueUs_ = 0;
  uint32_t resetBatDelayMs_ = 20;
};

}  // namespace ps2
