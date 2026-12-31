// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <cstdint>
#include "ps2_device.h"
#include "scancode2.h"

namespace ps2 {

// PS/2 (and AT) keyboard device, Scancode Set 2: host command handling,
// LED state, BAT after power-up/reset, make/break generation. Each make or
// break sequence is queued as one chunk, so a host abort never splits it.
class Ps2Keyboard {
 public:
  // Default minimum time between two make/break sequences. A cheap PS/2->USB
  // converter (PS2-04H, USB 13BA:0018) dropped events and stalled for 1 s when
  // a make and its break came closer than its 8 ms USB report interval;
  // 10 ms hold + 10 ms gap was mostly clean, but 5 of 12 test lines still
  // hit a 1 s stall at 10 ms against 0 of 18 at 12-20 ms (2026-12-31).
  // A real 8042 does not need it.
  static constexpr uint32_t kDefaultEventGapMs = 12;

  Ps2Keyboard(Ps2Hal& hal, int clkPin, int dataPin) : dev_(hal, clkPin, dataPin) {
    dev_.setChunkGapUs(kDefaultEventGapMs * 1000);
  }

  // Minimum time between two make/break sequences (0 = back to back).
  void setEventGapMs(uint32_t ms) { dev_.setChunkGapUs(ms * 1000); }
  uint32_t eventGapMs() const { return dev_.chunkGapUs() / 1000; }

  // Releases the lines and sends BAT (AA) after batDelayMs, like a keyboard
  // that has just been powered up.
  void begin(uint32_t batDelayMs);
  // Services the bus and the BAT timer. Call every 1-2 ms.
  bool poll();

  // Host +5 V appeared / disappeared (when the host power is sensed).
  void hostPowerOn(uint32_t batDelayMs);
  void hostPowerOff();

  // Queue one make/break sequence. False when scanning is disabled by the
  // host, the port is disabled, or the queue is full (see canQueue()).
  bool keyDown(Key key);
  bool keyUp(Key key);
  // Raw Set 2 bytes sent as one chunk (1..8 bytes). Not gated by scanning.
  bool sendRaw(const uint8_t* bytes, uint8_t len);

  bool canQueue(int chunks) const { return dev_.enabled() && dev_.freeSlots() >= chunks; }
  // All queued scancodes and replies are on the wire and BAT is done.
  bool idle() const { return dev_.idle() && !batPending_; }

  Ps2Device& device() { return dev_; }
  const Ps2Device& device() const { return dev_; }
  bool scanning() const { return scanning_; }
  bool batPending() const { return batPending_; }
  bool scrollLockLed() const { return ledScroll_; }
  bool numLockLed() const { return ledNum_; }
  bool capsLockLed() const { return ledCaps_; }
  uint8_t typematic() const { return typematic_; }
  uint8_t requestedScanSet() const { return requestedSet_; }
  // Delay between the ACK of a host reset (FF) and the BAT result (AA).
  void setResetBatDelayMs(uint32_t ms) { resetBatDelayMs_ = ms; }

 private:
  static void hostHandler(void* ctx, uint8_t byte, Ps2Device& dev);
  void onHostByte(uint8_t byte);
  void onCommand(uint8_t cmd);
  bool enqueue(const uint8_t codes[][8], const uint8_t lens[], Key key);
  void resetState();
  void scheduleBat(uint32_t delayMs);
  void updateHold() { dev_.setHold(batPending_ || pendingCmd_ >= 0); }

  Ps2Device dev_;

  bool scanning_ = true;
  bool ledScroll_ = false, ledNum_ = false, ledCaps_ = false;
  uint8_t requestedSet_ = 2;  // only Set 2 is generated; query answers 2
  uint8_t typematic_ = 0x2B;  // stored only (no autorepeat is generated)
  int pendingCmd_ = -1;       // ED / F3 / F0 awaiting its parameter byte
  bool batPending_ = false;
  uint32_t batDueUs_ = 0;
  uint32_t resetBatDelayMs_ = 20;
};

}  // namespace ps2
