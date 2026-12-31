// SPDX-License-Identifier: GPL-3.0-or-later
#include "ps2_keyboard.h"

namespace ps2 {

namespace {
constexpr uint8_t kAck = 0xFA;
constexpr uint8_t kResend = 0xFE;
constexpr uint8_t kBatOk = 0xAA;
}  // namespace

void Ps2Keyboard::begin(uint32_t batDelayMs) {
  dev_.setHostHandler(&Ps2Keyboard::hostHandler, this);
  dev_.begin();
  hostPowerOn(batDelayMs);
}

void Ps2Keyboard::resetState() {
  scanning_ = true;
  ledScroll_ = ledNum_ = ledCaps_ = false;
  requestedSet_ = 2;
  typematic_ = 0x2B;
  pendingCmd_ = -1;
}

void Ps2Keyboard::scheduleBat(uint32_t delayMs) {
  batPending_ = true;
  batDueUs_ = dev_.nowUs() + delayMs * 1000UL;
  updateHold();
}

void Ps2Keyboard::hostPowerOn(uint32_t batDelayMs) {
  dev_.setEnabled(true);
  resetState();
  scheduleBat(batDelayMs);
}

void Ps2Keyboard::hostPowerOff() {
  dev_.setEnabled(false);
  resetState();
  batPending_ = false;
  updateHold();
}

bool Ps2Keyboard::poll() {
  const bool any = dev_.poll();
  if (batPending_ && (int32_t)(dev_.nowUs() - batDueUs_) >= 0) {
    batPending_ = false;
    dev_.queueReply(kBatOk);
    updateHold();
  }
  return any;
}

void Ps2Keyboard::hostHandler(void* ctx, uint8_t byte, Ps2Device&) {
  static_cast<Ps2Keyboard*>(ctx)->onHostByte(byte);
}

void Ps2Keyboard::onHostByte(uint8_t b) {
  if (b == kResend) {
    dev_.resendLast();
    return;
  }
  // Parameters are < 0x80; a command byte instead cancels the pending one.
  if (pendingCmd_ >= 0 && b < 0x80) {
    const int cmd = pendingCmd_;
    pendingCmd_ = -1;
    updateHold();
    dev_.queueReply(kAck);
    if (cmd == 0xED) {
      ledScroll_ = (b & 0x01) != 0;
      ledNum_ = (b & 0x02) != 0;
      ledCaps_ = (b & 0x04) != 0;
    } else if (cmd == 0xF3) {
      typematic_ = b;
    } else if (cmd == 0xF0) {
      if (b == 0) dev_.queueReply(2);  // query: we always generate Set 2
      else requestedSet_ = b;
    }
    return;
  }
  pendingCmd_ = -1;
  updateHold();
  onCommand(b);
}

void Ps2Keyboard::onCommand(uint8_t cmd) {
  switch (cmd) {
    case 0xFF:  // reset: ACK, self-test, AA
      dev_.clearAll();
      resetState();
      dev_.queueReply(kAck);
      scheduleBat(resetBatDelayMs_);
      break;
    case 0xF2:  // identify: MF2 keyboard
      dev_.queueReply(kAck);
      dev_.queueReply(0xAB);
      dev_.queueReply(0x83);
      break;
    case 0xED:  // set LEDs, parameter follows
    case 0xF3:  // set typematic rate/delay, parameter follows
    case 0xF0:  // get/set scan code set, parameter follows
      dev_.queueReply(kAck);
      pendingCmd_ = cmd;
      updateHold();
      break;
    case 0xF4:  // enable scanning; clears the output buffer
      dev_.clearNormal();
      scanning_ = true;
      dev_.queueReply(kAck);
      break;
    case 0xF5:  // disable scanning, load defaults
      dev_.clearNormal();
      scanning_ = false;
      typematic_ = 0x2B;
      dev_.queueReply(kAck);
      break;
    case 0xF6:  // load defaults, keep scanning
      dev_.clearNormal();
      scanning_ = true;
      typematic_ = 0x2B;
      dev_.queueReply(kAck);
      break;
    case 0xEE:  // echo
      dev_.queueReply(0xEE);
      break;
    case 0xF7: case 0xF8: case 0xF9: case 0xFA:  // Set 3 key types: no-op
      dev_.queueReply(kAck);
      break;
    default:
      dev_.queueReply(kResend);
      break;
  }
}

bool Ps2Keyboard::enqueue(const uint8_t codes[][8], const uint8_t lens[], Key key) {
  if (!scanning_ || !dev_.enabled()) return false;
  const uint8_t idx = static_cast<uint8_t>(key);
  Packet p;
  p.len = lens[idx];
  if (p.len == 0) return true;  // e.g. Pause has no break code
  for (uint8_t i = 0; i < p.len; i++) p.data[i] = codes[idx][i];
  return dev_.queue(p);
}

bool Ps2Keyboard::keyDown(Key key) { return enqueue(kMakeCodes, kMakeLen, key); }
bool Ps2Keyboard::keyUp(Key key) { return enqueue(kBreakCodes, kBreakLen, key); }

bool Ps2Keyboard::sendRaw(const uint8_t* bytes, uint8_t len) {
  if (len == 0 || len > 8 || !dev_.enabled()) return false;
  Packet p;
  p.len = len;
  for (uint8_t i = 0; i < len; i++) p.data[i] = bytes[i];
  return dev_.queue(p);
}

}  // namespace ps2
