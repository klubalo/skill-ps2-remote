// SPDX-License-Identifier: GPL-3.0-or-later
#include "ps2_device.h"

namespace ps2 {

namespace {
// Device-generated clock ~12.5 kHz (spec: 10-16.7 kHz).
constexpr uint32_t kQuarterUs = 20;   // DATA changes / is sampled mid high phase
constexpr uint32_t kHalfUs = 40;      // CLK low phase
constexpr uint32_t kIdleUs = 50;      // bus idle time required before sending
constexpr uint32_t kByteGapUs = 500;  // minimum gap between our frames
constexpr uint32_t kGlitchUs = 5;     // request-to-send confirmation delay
constexpr uint8_t kResend = 0xFE;

bool OddParityBit(uint8_t b) {
  uint8_t ones = 0;
  for (; b; b = (uint8_t)(b >> 1)) ones = (uint8_t)(ones + (b & 1));
  return (ones & 1) == 0;  // parity bit makes the total number of ones odd
}
}  // namespace

Ps2Device::Ps2Device(Ps2Hal& hal, int clkPin, int dataPin)
    : hal_(hal), clkPin_(clkPin), dataPin_(dataPin) {}

void Ps2Device::begin() {
  hal_.initPin(clkPin_);
  hal_.initPin(dataPin_);
  lastFrameEndUs_ = hal_.nowUs();
}

void Ps2Device::setEnabled(bool en) {
  goHi(clkPin_);
  goHi(dataPin_);
  clearAll();
  enabled_ = en;
  lastFrameEndUs_ = hal_.nowUs();
}

bool Ps2Device::queue(const Packet& p) {
  if (p.len == 0 || p.len > 8 || !normal_.pushBack(p)) {
    stats_.dropped++;
    return false;
  }
  return true;
}

bool Ps2Device::queueReply(const Packet& p) {
  if (p.len == 0 || p.len > 8 || !replies_.pushBack(p)) {
    stats_.dropped++;
    return false;
  }
  return true;
}

bool Ps2Device::queueReply(uint8_t b) {
  Packet p;
  p.len = 1;
  p.data[0] = b;
  return queueReply(p);
}

void Ps2Device::resendLast() {
  // Spec: repeat the last byte; if that was itself a resend request,
  // repeat the last byte that was not.
  Packet p;
  p.len = 1;
  p.data[0] = (lastSent_ == kResend) ? lastNonResend_ : lastSent_;
  rPos_ = 0;
  if (!replies_.pushFront(p)) stats_.dropped++;
}

void Ps2Device::clearNormal() {
  normal_.clear();
  nPos_ = 0;
}

void Ps2Device::clearAll() {
  clearNormal();
  replies_.clear();
  rPos_ = 0;
}

bool Ps2Device::linesIdleFor(uint32_t us) {
  const uint32_t t0 = hal_.nowUs();
  do {
    if (!hal_.read(clkPin_) || !hal_.read(dataPin_)) return false;
    hal_.delayUs(5);
  } while ((uint32_t)(hal_.nowUs() - t0) < us);
  return true;
}

void Ps2Device::clockPulse() {
  goLo(clkPin_);
  hal_.delayUs(kHalfUs);
  goHi(clkPin_);
  hal_.delayUs(kQuarterUs);
}

Ps2Device::TxResult Ps2Device::sendByte(uint8_t b) {
  // 11-bit frame: start 0, data LSB first, odd parity, stop 1. The host
  // samples DATA on our falling CLK edges.
  uint16_t frame = (uint16_t)(b << 1);
  if (OddParityBit(b)) frame = (uint16_t)(frame | (1u << 9));
  frame = (uint16_t)(frame | (1u << 10));

  hal_.criticalEnter();
  if (!hal_.read(clkPin_) || !hal_.read(dataPin_)) {
    hal_.criticalExit();
    return TxResult::NotStarted;
  }
  TxResult res = TxResult::Sent;
  for (int i = 0; i < 11; i++) {
    if (frame & (1u << i)) goHi(dataPin_);
    else goLo(dataPin_);
    hal_.delayUs(kQuarterUs);
    // Host holding CLK low before the 11th clock = abort (it wants the bus).
    if (!hal_.read(clkPin_)) {
      res = TxResult::Aborted;
      break;
    }
    clockPulse();
  }
  goHi(dataPin_);
  hal_.criticalExit();
  return res;
}

Ps2Device::RxResult Ps2Device::receiveByte(uint8_t& out) {
  // Entered in request-to-send state (CLK high, DATA low = start bit). The
  // host changes DATA while CLK is low; we sample it in the high phase.
  uint8_t data = 0;
  uint8_t ones = 0;
  int parity = 0;
  int stop = 0;
  RxResult res = RxResult::Ok;

  hal_.criticalEnter();
  hal_.delayUs(kQuarterUs);
  for (int i = 0; i < 10; i++) {  // 8 data bits, parity, stop
    clockPulse();
    if (!hal_.read(clkPin_)) {
      res = RxResult::Aborted;
      break;
    }
    const int bit = hal_.read(dataPin_);
    if (i < 8) {
      if (bit) {
        data = (uint8_t)(data | (1u << i));
        ones++;
      }
    } else if (i == 8) {
      parity = bit;
    } else {
      stop = bit;
    }
    hal_.delayUs(kQuarterUs);
  }
  if (res == RxResult::Ok && !stop) {
    // Framing error: keep clocking until the host releases DATA.
    for (int k = 0; k < 16 && !hal_.read(dataPin_); k++) {
      clockPulse();
      hal_.delayUs(kQuarterUs);
    }
    res = RxResult::FramingError;
  } else if (res == RxResult::Ok) {
    // Acknowledge: DATA low during the 11th clock pulse.
    goLo(dataPin_);
    hal_.delayUs(5);
    clockPulse();
    goHi(dataPin_);
    if (((ones + parity) & 1) == 0) res = RxResult::ParityError;
  }
  goHi(clkPin_);
  goHi(dataPin_);
  hal_.criticalExit();
  out = data;
  return res;
}

void Ps2Device::serviceHost() {
  uint8_t b = 0;
  const RxResult r = receiveByte(b);
  lastFrameEndUs_ = hal_.nowUs();
  switch (r) {
    case RxResult::Aborted:
      stats_.rxAborts++;
      return;
    case RxResult::ParityError:
    case RxResult::FramingError:
      if (r == RxResult::ParityError) stats_.rxParityErrors++;
      else stats_.rxFramingErrors++;
      rPos_ = 0;
      if (!replies_.pushFront(Packet{1, {kResend}})) stats_.dropped++;
      return;
    case RxResult::Ok:
      break;
  }
  stats_.rxBytes++;
  logByte(hostLog_, hostLogCount_, b);
  if (b != kResend) {
    // A new command makes replies to an earlier one obsolete, and an
    // interrupted chunk restarts from its first byte. FE keeps both.
    replies_.clear();
    rPos_ = 0;
    nPos_ = 0;
  }
  if (handler_) handler_(handlerCtx_, b, *this);
}

void Ps2Device::noteSent(uint8_t b) {
  lastSent_ = b;
  if (b != kResend) lastNonResend_ = b;
  stats_.txBytes++;
  logByte(sentLog_, sentLogCount_, b);
}

template <class Q>
bool Ps2Device::sendFrom(Q& q, uint8_t& pos) {
  Packet& p = q.front();
  const uint8_t b = p.data[pos];
  const TxResult r = sendByte(b);
  lastFrameEndUs_ = hal_.nowUs();
  if (r == TxResult::Sent) {
    noteSent(b);
    if (++pos >= p.len) {
      q.popFront();
      pos = 0;
    }
  } else if (r == TxResult::Aborted) {
    stats_.txAborts++;
    pos = 0;  // retransmit the whole chunk once the host releases the bus
  }
  return r != TxResult::NotStarted;
}

bool Ps2Device::poll() {
  if (!enabled_) return false;
  const int clk = hal_.read(clkPin_);
  const int data = hal_.read(dataPin_);
  if (clk && !data) {
    // Request-to-send: host released CLK while holding DATA low.
    hal_.delayUs(kGlitchUs);
    if (hal_.read(clkPin_) && !hal_.read(dataPin_)) {
      serviceHost();
      return true;
    }
    return false;
  }
  if (!clk) {  // host inhibits communication
    noteBlocked();
    return false;
  }

  const bool haveReply = !replies_.empty();
  if (!haveReply && (hold_ || normal_.empty())) {
    blocked_ = false;  // nothing to send: a hold now is no stall
    return false;
  }
  const uint32_t now = hal_.nowUs();
  if ((uint32_t)(now - lastFrameEndUs_) < kByteGapUs) return false;
  if (!haveReply && nPos_ == 0 && (uint32_t)(now - lastChunkEndUs_) < chunkGapUs_) return false;
  if (!linesIdleFor(kIdleUs)) {
    noteBlocked();
    return false;
  }
  noteUnblocked();
  if (haveReply) return sendFrom(replies_, rPos_);
  const int before = normal_.size();
  const bool any = sendFrom(normal_, nPos_);
  if (normal_.size() < before) {
    lastChunkEndUs_ = hal_.nowUs();
    stats_.events++;
  }
  return any;
}

void Ps2Device::noteBlocked() {
  const bool pending = !replies_.empty() || (!hold_ && !normal_.empty());
  if (!pending) {
    blocked_ = false;
    return;
  }
  if (!blocked_) {
    blocked_ = true;
    blockedSinceUs_ = hal_.nowUs();
  }
}

void Ps2Device::noteUnblocked() {
  if (!blocked_) return;
  blocked_ = false;
  const uint32_t us = hal_.nowUs() - blockedSinceUs_;
  if (us < kStallUs) return;
  const uint32_t ms = us / 1000;
  stats_.stalls++;
  stats_.stallMsTotal += ms;
  if (ms > stats_.stallMsMax) stats_.stallMsMax = ms;
}

void Ps2Device::logByte(uint8_t* log, uint8_t& count, uint8_t b) {
  if (count < kLogLen) {
    log[count++] = b;
    return;
  }
  for (uint8_t i = 1; i < kLogLen; i++) log[i - 1] = log[i];
  log[kLogLen - 1] = b;
}

uint8_t Ps2Device::copyLog(const uint8_t* log, uint8_t count, uint8_t* out) {
  for (uint8_t i = 0; i < count; i++) out[i] = log[i];
  return count;
}

}  // namespace ps2
