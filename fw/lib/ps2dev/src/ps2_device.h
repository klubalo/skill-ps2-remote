// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <cstdint>
#include "ps2_hal.h"

namespace ps2 {

// One "chunk" of device->host data: a single reply byte, one make/break
// scancode sequence, or one mouse packet. If the host aborts the transfer of
// a chunk, the whole chunk is retransmitted (PS/2 device rule).
struct Packet {
  uint8_t len = 0;
  uint8_t data[8] = {0, 0, 0, 0, 0, 0, 0, 0};
};

// Fixed-size packet ring with push-front (used to insert resend replies).
template <uint8_t N>
class PacketRing {
 public:
  bool pushBack(const Packet& p) {
    if (count_ >= N) return false;
    buf_[(uint8_t)((head_ + count_) % N)] = p;
    count_++;
    return true;
  }
  bool pushFront(const Packet& p) {
    if (count_ >= N) return false;
    head_ = (uint8_t)((head_ + N - 1) % N);
    buf_[head_] = p;
    count_++;
    return true;
  }
  Packet& front() { return buf_[head_]; }
  void popFront() {
    if (count_ == 0) return;
    head_ = (uint8_t)((head_ + 1) % N);
    count_--;
  }
  void clear() { head_ = count_ = 0; }
  uint8_t size() const { return count_; }
  bool empty() const { return count_ == 0; }

 private:
  Packet buf_[N];
  uint8_t head_ = 0, count_ = 0;
};

struct Ps2Stats {
  uint32_t txBytes = 0;
  uint32_t rxBytes = 0;
  uint32_t txAborts = 0;         // host pulled CLK low before the 11th clock
  uint32_t rxAborts = 0;         // host took CLK back while we clocked it in
  uint32_t rxParityErrors = 0;
  uint32_t rxFramingErrors = 0;
  uint32_t dropped = 0;          // packets rejected because a queue was full
  uint32_t events = 0;           // normal chunks (key events, mouse packets) delivered
  // The host kept the bus (CLK low or lines busy) for >= kStallUs while we had
  // data to send. A PS2-04H converter does this for ~1 s after it has silently
  // dropped key events, so a stall during typing means text was probably lost.
  uint32_t stalls = 0;
  uint32_t stallMsMax = 0;       // longest such wait
  uint32_t stallMsTotal = 0;
};

// PS/2 wire-level device core (one port: CLK + DATA).
//
// The DEVICE generates the clock in both directions. Device->host: we clock
// out 11-bit frames when the bus has been idle >= 50 us. Host->device: the
// host signals request-to-send (CLK released, DATA low) and we clock the
// byte in, then acknowledge it on the 11th clock.
//
// Context: poll() does at most one frame (~1 ms with interrupts masked) and
// must be called at least every few ms (the host gives up after ~15 ms of
// waiting for our clock). poll(), queue*() and the protocol handlers must
// all run in one non-preemptive context (on ESP8266: the Ticker/SYS task and
// the Arduino loop never preempt each other between yield points).
class Ps2Device {
 public:
  using HostHandler = void (*)(void* ctx, uint8_t byte, Ps2Device& dev);
  static constexpr uint8_t kQueueCap = 32;
  static constexpr uint8_t kReplyCap = 8;
  static constexpr uint8_t kLogLen = 16;
  static constexpr uint32_t kStallUs = 100000;  // a host hold this long with data pending = a stall

  Ps2Device(Ps2Hal& hal, int clkPin, int dataPin);

  // Configures and releases both lines.
  void begin();

  // Services the bus once: receives one host byte when the host requests to
  // send, otherwise transmits at most one byte of the next chunk. Returns
  // true if a frame was clocked (or attempted).
  bool poll();

  // Normal traffic (scancodes, mouse packets). False if the queue is full.
  bool queue(const Packet& p);
  // Replies to host commands; sent before normal traffic.
  bool queueReply(uint8_t b);
  bool queueReply(const Packet& p);
  // Host sent FE: repeat our last byte, then continue where we were.
  void resendLast();

  void clearNormal();   // drop queued normal chunks (also the one in flight)
  void clearAll();      // and pending replies

  // Hold normal traffic (e.g. while a command parameter byte is expected or
  // during the BAT delay). Replies are still sent.
  void setHold(bool hold) { hold_ = hold; }
  bool hold() const { return hold_; }

  // Minimum time from the end of one normal chunk to the start of the next
  // (replies are not delayed). Cheap PS/2->USB converters lose events that
  // arrive closer together than their USB report interval (8 ms).
  void setChunkGapUs(uint32_t us) { chunkGapUs_ = us; }
  uint32_t chunkGapUs() const { return chunkGapUs_; }

  // Disabled = host unpowered: lines released and ignored, queues cleared.
  void setEnabled(bool en);
  bool enabled() const { return enabled_; }

  int freeSlots() const { return kQueueCap - normal_.size(); }
  int queued() const { return normal_.size(); }
  int queuedReplies() const { return replies_.size(); }
  bool idle() const { return normal_.empty() && replies_.empty(); }

  void setHostHandler(HostHandler cb, void* ctx) { handler_ = cb; handlerCtx_ = ctx; }
  Ps2Hal& hal() { return hal_; }
  uint32_t nowUs() { return hal_.nowUs(); }
  const Ps2Stats& stats() const { return stats_; }
  int clkPin() const { return clkPin_; }
  int dataPin() const { return dataPin_; }

  // Last bytes received from / sent to the host, oldest first. Returns count.
  uint8_t hostLog(uint8_t* out) const { return copyLog(hostLog_, hostLogCount_, out); }
  uint8_t sentLog(uint8_t* out) const { return copyLog(sentLog_, sentLogCount_, out); }

 private:
  enum class TxResult { Sent, Aborted, NotStarted };
  enum class RxResult { Ok, ParityError, FramingError, Aborted };

  void goHi(int pin) { hal_.release(pin); }
  void goLo(int pin) { hal_.driveLow(pin); }
  bool linesIdleFor(uint32_t us);
  void noteBlocked();            // the host holds the bus: a stall starts if data is pending
  void noteUnblocked();          // the bus is ours again: count the stall if it was long
  void clockPulse();
  TxResult sendByte(uint8_t b);
  RxResult receiveByte(uint8_t& out);
  void serviceHost();
  template <class Q>
  bool sendFrom(Q& q, uint8_t& pos);
  void noteSent(uint8_t b);
  static void logByte(uint8_t* log, uint8_t& count, uint8_t b);
  static uint8_t copyLog(const uint8_t* log, uint8_t count, uint8_t* out);

  Ps2Hal& hal_;
  int clkPin_, dataPin_;
  HostHandler handler_ = nullptr;
  void* handlerCtx_ = nullptr;

  PacketRing<kQueueCap> normal_;
  PacketRing<kReplyCap> replies_;
  uint8_t nPos_ = 0;  // next byte of normal_.front() to send
  uint8_t rPos_ = 0;  // next byte of replies_.front() to send
  bool hold_ = false;
  bool enabled_ = true;
  uint32_t lastFrameEndUs_ = 0;
  uint32_t chunkGapUs_ = 0;
  uint32_t lastChunkEndUs_ = 0;
  bool blocked_ = false;         // data pending, host holding the bus
  uint32_t blockedSinceUs_ = 0;

  uint8_t lastSent_ = 0xFA;
  uint8_t lastNonResend_ = 0xFA;
  Ps2Stats stats_;
  uint8_t hostLog_[kLogLen] = {};
  uint8_t sentLog_[kLogLen] = {};
  uint8_t hostLogCount_ = 0, sentLogCount_ = 0;
};

}  // namespace ps2
