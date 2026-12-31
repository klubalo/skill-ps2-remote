// SPDX-License-Identifier: GPL-3.0-or-later
#include "ps2_mouse.h"

namespace ps2 {

namespace {
constexpr uint8_t kAck = 0xFA;
constexpr uint8_t kResend = 0xFE;
constexpr uint8_t kBatOk = 0xAA;
constexpr int32_t kMaxXY = 127;
constexpr int32_t kMaxZ = 7;

int32_t Clamp(int32_t v, int32_t lim) { return v > lim ? lim : (v < -lim ? -lim : v); }
bool Bit(uint8_t v, int i) { return ((v >> i) & 1) != 0; }
}  // namespace

void Ps2Mouse::begin(uint32_t batDelayMs) {
  dev_.setHostHandler(&Ps2Mouse::hostHandler, this);
  dev_.begin();
  hostPowerOn(batDelayMs);
}

void Ps2Mouse::resetState(bool keepIdentity) {
  mode_ = prevMode_ = Mode::Stream;
  dataReporting_ = false;
  sampleRate_ = 100;
  resolution_ = 2;
  scale21_ = false;
  lastRates_[0] = lastRates_[1] = lastRates_[2] = 0;
  if (!keepIdentity) {
    hasWheel_ = has45_ = false;
    deviceId_ = 0x00;
  }
  pendingCmd_ = -1;
  buttons_ = reportedButtons_ = 0;
  clearMotion();
}

void Ps2Mouse::checkKnock() {
  if (lastRates_[0] == 200 && lastRates_[1] == 100 && lastRates_[2] == 80) {
    hasWheel_ = true;
    if (deviceId_ == 0x00) deviceId_ = 0x03;
  } else if (lastRates_[0] == 200 && lastRates_[1] == 200 && lastRates_[2] == 80 && hasWheel_) {
    has45_ = true;
    deviceId_ = 0x04;
  }
}

void Ps2Mouse::clearMotion() {
  accX_ = accY_ = accZ_ = 0;
  reportedButtons_ = buttons_;
}

void Ps2Mouse::scheduleBat(uint32_t delayMs) {
  batPending_ = true;
  batDueUs_ = dev_.nowUs() + delayMs * 1000UL;
  updateHold();
}

void Ps2Mouse::hostPowerOn(uint32_t batDelayMs) {
  dev_.setEnabled(true);
  resetState(false);
  scheduleBat(batDelayMs);
}

void Ps2Mouse::hostPowerOff() {
  dev_.setEnabled(false);
  resetState(false);
  batPending_ = false;
  updateHold();
}

const char* Ps2Mouse::modeName() const {
  switch (mode_) {
    case Mode::Remote: return "remote";
    case Mode::Wrap: return "wrap";
    default: return "stream";
  }
}

int32_t Ps2Mouse::scaled(int32_t v) const {
  if (!scale21_) return v;
  const int32_t a = v < 0 ? -v : v;
  int32_t r;
  if (a <= 1) r = a;
  else if (a == 2) r = 1;
  else if (a == 3) r = 3;
  else if (a == 4) r = 6;
  else if (a == 5) r = 9;
  else r = 2 * a;
  return v < 0 ? -r : r;
}

Packet Ps2Mouse::takePacket() {
  const int32_t dx = Clamp(accX_, kMaxXY);
  const int32_t dy = Clamp(accY_, kMaxXY);
  const int32_t dz = Clamp(accZ_, kMaxZ);
  accX_ -= dx;
  accY_ -= dy;
  accZ_ -= dz;
  const int32_t sx = scaled(dx);
  const int32_t sy = scaled(dy);
  // Wheel (Z) byte: positive = wheel towards the user (scroll down).
  const int32_t z = -dz;

  Packet p;
  p.len = hasWheel_ ? 4 : 3;
  p.data[0] = (uint8_t)((buttons_ & 0x07) | 0x08 | (sx < 0 ? 0x10 : 0) | (sy < 0 ? 0x20 : 0));
  p.data[1] = (uint8_t)(sx & 0xFF);
  p.data[2] = (uint8_t)(sy & 0xFF);
  if (hasWheel_) {
    if (has45_) {
      p.data[3] = (uint8_t)((z & 0x0F) | (Bit(buttons_, 3) ? 0x10 : 0) | (Bit(buttons_, 4) ? 0x20 : 0));
    } else {
      p.data[3] = (uint8_t)(z & 0xFF);
    }
  }
  reportedButtons_ = buttons_;
  return p;
}

bool Ps2Mouse::move(int32_t dx, int32_t dy, int32_t wheel) {
  if (!reporting()) return false;
  accX_ += dx;
  accY_ += dy;
  accZ_ += wheel;
  return true;
}

bool Ps2Mouse::setButton(Button b, bool down) {
  if (!reporting()) return false;
  const uint8_t m = (uint8_t)(1u << static_cast<int>(b));
  const uint8_t next = down ? (uint8_t)(buttons_ | m) : (uint8_t)(buttons_ & ~m);
  if (next == buttons_) return true;
  // An unreported state would be lost by this change: push it out first.
  if (mode_ == Mode::Stream && buttons_ != reportedButtons_) {
    if (!dev_.queue(takePacket())) return false;
    lastReportUs_ = dev_.nowUs();
  }
  buttons_ = next;
  return true;
}

bool Ps2Mouse::poll() {
  bool any = dev_.poll();
  const uint32_t now = dev_.nowUs();
  if (batPending_ && (int32_t)(now - batDueUs_) >= 0) {
    batPending_ = false;
    dev_.queueReply(kBatOk);
    dev_.queueReply(deviceId_);
    updateHold();
  }
  // Stream reports at the host sample rate; keep at most two packets queued
  // so motion stays fresh.
  if (mode_ == Mode::Stream && dataReporting_ && !batPending_ && hasPending() && dev_.queued() < 2) {
    const uint32_t interval = 1000000UL / (sampleRate_ ? sampleRate_ : 100);
    if ((uint32_t)(now - lastReportUs_) >= interval) {
      if (dev_.queue(takePacket())) lastReportUs_ = now;
      any = true;
    }
  }
  return any;
}

void Ps2Mouse::hostHandler(void* ctx, uint8_t byte, Ps2Device&) {
  static_cast<Ps2Mouse*>(ctx)->onHostByte(byte);
}

void Ps2Mouse::onHostByte(uint8_t cmd) {
  if (mode_ == Mode::Wrap) {
    if (cmd == 0xEC) {  // leave wrap mode
      mode_ = prevMode_;
      clearMotion();
      dev_.queueReply(kAck);
    } else if (cmd == 0xFF) {
      onCommand(cmd);
    } else {
      dev_.queueReply(cmd);  // echo, including FE
    }
    return;
  }
  if (cmd == kResend) {
    dev_.resendLast();
    return;
  }
  // Parameter bytes are < 0xE6; a command byte cancels the pending command.
  if (pendingCmd_ >= 0 && cmd < 0xE6) {
    bool valid = false;
    if (pendingCmd_ == 0xF3) {
      switch (cmd) {
        case 10: case 20: case 40: case 60: case 80: case 100: case 200:
          valid = true;
          sampleRate_ = cmd;
          lastRates_[0] = lastRates_[1];
          lastRates_[1] = lastRates_[2];
          lastRates_[2] = cmd;
          checkKnock();
          break;
        default:
          break;
      }
    } else if (cmd <= 3) {  // E8 resolution
      valid = true;
      resolution_ = cmd;
    }
    if (!valid) {
      dev_.queueReply(kResend);  // invalid argument: ask again, stay pending
      return;
    }
    pendingCmd_ = -1;
    updateHold();
    dev_.queueReply(kAck);
    return;
  }
  pendingCmd_ = -1;
  updateHold();
  onCommand(cmd);
}

void Ps2Mouse::onCommand(uint8_t cmd) {
  switch (cmd) {
    case 0xFF:  // reset: ACK, self-test, AA 00
      dev_.clearAll();
      resetState(false);
      dev_.queueReply(kAck);
      scheduleBat(resetBatDelayMs_);
      break;
    case 0xF6:  // defaults
      dev_.clearNormal();
      resetState(true);
      dev_.queueReply(kAck);
      break;
    case 0xF5:  // disable data reporting, reset counters
      dev_.clearNormal();
      dataReporting_ = false;
      clearMotion();
      dev_.queueReply(kAck);
      break;
    case 0xF4:  // enable data reporting
      dataReporting_ = true;
      lastReportUs_ = dev_.nowUs();
      dev_.queueReply(kAck);
      break;
    case 0xF3:  // set sample rate, parameter follows
    case 0xE8:  // set resolution, parameter follows
      dev_.queueReply(kAck);
      pendingCmd_ = cmd;
      updateHold();
      break;
    case 0xE7:
      scale21_ = true;
      dev_.queueReply(kAck);
      break;
    case 0xE6:
      scale21_ = false;
      dev_.queueReply(kAck);
      break;
    case 0xF2:  // identify (the ID itself changes on the rate knocks, see checkKnock)
      lastRates_[0] = lastRates_[1] = lastRates_[2] = 0;
      dev_.queueReply(kAck);
      dev_.queueReply(deviceId_);
      break;
    case 0xEA:  // stream mode
      mode_ = Mode::Stream;
      clearMotion();
      dev_.queueReply(kAck);
      break;
    case 0xF0:  // remote mode
      mode_ = Mode::Remote;
      dev_.clearNormal();
      clearMotion();
      dev_.queueReply(kAck);
      break;
    case 0xEE:  // wrap mode
      prevMode_ = mode_;
      mode_ = Mode::Wrap;
      dev_.clearNormal();
      clearMotion();
      dev_.queueReply(kAck);
      break;
    case 0xEC:  // reset wrap mode while not wrapping: no-op
      dev_.queueReply(kAck);
      break;
    case 0xEB:  // read data (one packet), mainly for remote mode
      dev_.queueReply(kAck);
      dev_.queueReply(takePacket());
      break;
    case 0xE9: {  // status: ACK + 3 bytes
      dev_.queueReply(kAck);
      Packet st;
      st.len = 3;
      uint8_t b0 = 0;
      if (Bit(buttons_, 1)) b0 |= 0x01;  // right
      if (Bit(buttons_, 2)) b0 |= 0x02;  // middle
      if (Bit(buttons_, 0)) b0 |= 0x04;  // left
      if (scale21_) b0 |= 0x10;
      if (dataReporting_) b0 |= 0x20;
      if (mode_ == Mode::Remote) b0 |= 0x40;
      st.data[0] = b0;
      st.data[1] = resolution_;
      st.data[2] = sampleRate_;
      dev_.queueReply(st);
      break;
    }
    default:
      dev_.queueReply(kResend);
      break;
  }
}

}  // namespace ps2
