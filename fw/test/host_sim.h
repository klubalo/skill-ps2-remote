// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
// Simulated PS/2 host (PC keyboard controller or PS/2->USB converter) for the
// device library, written from the PS/2 specification:
//
//  * The DEVICE generates every clock pulse, in both directions.
//  * Device->host: the host samples DATA on each falling CLK edge; it may
//    inhibit (hold CLK low) at any time, e.g. after every byte like an 8042,
//    or abort a frame in progress to send a command.
//  * Host->device: CLK low >= 100 us, DATA low, CLK released; then the host
//    changes DATA while CLK is low (after each falling edge) and checks the
//    device's ACK (DATA low) at the 11th falling edge. If the device does not
//    start clocking within 15 ms the host gives up.
//  * Like real hosts, it waits for a reply before sending its next byte.
//
// The simulation runs in 1 us steps; the HAL's delayUs() advances it, so the
// device code under test runs unmodified.
#include <cstdint>
#include <cstdio>
#include <deque>
#include <vector>
#include "ps2_hal.h"

namespace ps2test {

class SimBus : public ps2::Ps2Hal {
 public:
  static constexpr int kKbClk = 10, kKbData = 11, kMsClk = 12, kMsData = 13;

  struct Port {
    int clk = 0, data = 0;
    // device -> host
    std::vector<uint8_t> rx;
    std::vector<uint32_t> rxUs;  // time each rx byte was complete
    int rxErrors = 0;
    uint32_t inhibitAfterByteUs = 0;  // 8042-style hold after each byte
    // abort injection: during byte #abortByte (index into rx), at bit #abortBit
    int abortByte = -1, abortBit = -1;
    uint32_t abortHoldUs = 0;
    int aborts = 0;
    // host -> device
    struct Tx { uint8_t b; bool badParity; };
    std::deque<Tx> txq;
    std::vector<Tx> afterAbort;  // queued when the injected abort fires
    std::vector<uint8_t> sent;  // bytes the device acknowledged
    int txAcks = 0, txNoAck = 0, txTimeouts = 0;

    // internal state
    int prevClk = 1;
    int rxBit = 0;
    uint16_t rxShift = 0;
    uint32_t lastEdgeUs = 0;
    bool inhibiting = false;
    uint32_t inhibitUntil = 0;
    enum Phase { Idle, ReqClkLow, Bits, WaitRelease } phase = Idle;
    uint32_t phaseStart = 0;
    int txEdge = 0;
    uint16_t txFrame = 0;
    bool awaitingReply = false;
    size_t rxAtSend = 0;
    uint32_t awaitStart = 0;
  };

  SimBus() {
    kb.clk = kKbClk; kb.data = kKbData;
    ms.clk = kMsClk; ms.data = kMsData;
  }

  // ---- Ps2Hal (device side) ----
  void initPin(int pin) override { lines_[pin].dev = false; }
  void driveLow(int pin) override { lines_[pin].dev = true; }
  void release(int pin) override { lines_[pin].dev = false; }
  int read(int pin) override { return level(pin); }
  void delayUs(uint32_t us) override { advance(us); }
  uint32_t nowUs() override { return now_; }
  void criticalEnter() override {}
  void criticalExit() override {}

  // ---- simulation control ----
  uint32_t now() const { return now_; }
  void advance(uint32_t us) {
    for (uint32_t i = 0; i < us; i++) {
      now_++;
      step(kb);
      step(ms);
    }
  }
  Port& port(int i) { return i == 0 ? kb : ms; }
  void send(int p, uint8_t b, bool badParity = false) { port(p).txq.push_back({b, badParity}); }
  // Host loses power: it stops pulling anything and ignores the bus.
  void setPowered(bool on) { powered_ = on; }

  Port kb, ms;

 private:
  struct Line { bool host = false; bool dev = false; };
  int level(int pin) const { return (lines_[pin].host || lines_[pin].dev) ? 0 : 1; }

  static bool OddParityBit(uint8_t b) {
    int ones = 0;
    for (; b; b = (uint8_t)(b >> 1)) ones += b & 1;
    return (ones & 1) == 0;
  }

  void finishRx(Port& p) {
    const uint16_t f = p.rxShift;
    const uint8_t b = (uint8_t)((f >> 1) & 0xFF);
    const bool start = (f & 1) != 0;
    const bool parity = ((f >> 9) & 1) != 0;
    const bool stop = ((f >> 10) & 1) != 0;
    if (start || !stop || parity != OddParityBit(b)) p.rxErrors++;
    else {
      p.rx.push_back(b);
      p.rxUs.push_back(now_);
    }
    p.rxBit = 0;
    p.rxShift = 0;
    if (p.inhibitAfterByteUs) {
      lines_[p.clk].host = true;
      p.inhibiting = true;
      p.inhibitUntil = now_ + p.inhibitAfterByteUs;
    }
  }

  void step(Port& p) {
    if (!powered_) {
      lines_[p.clk].host = lines_[p.data].host = false;
      p.prevClk = level(p.clk);
      return;
    }
    const int clk = level(p.clk);
    const bool falling = p.prevClk == 1 && clk == 0;
    p.prevClk = clk;

    if (p.inhibiting && (int32_t)(now_ - p.inhibitUntil) >= 0) {
      p.inhibiting = false;
      lines_[p.clk].host = false;
    }

    switch (p.phase) {
      case Port::Idle: {
        if (falling && !lines_[p.clk].host) {
          if (p.rxBit > 0 && now_ - p.lastEdgeUs > 2000) { p.rxBit = 0; p.rxShift = 0; }
          p.rxShift = (uint16_t)(p.rxShift | (level(p.data) << p.rxBit));
          p.rxBit++;
          p.lastEdgeUs = now_;
          if (p.abortByte == (int)p.rx.size() && p.rxBit == p.abortBit) {
            // Abort the frame in progress: hold CLK low, drop the partial byte.
            lines_[p.clk].host = true;
            p.inhibiting = true;
            p.inhibitUntil = now_ + p.abortHoldUs;
            p.rxBit = 0;
            p.rxShift = 0;
            p.abortByte = -1;
            p.aborts++;
            for (const Port::Tx& t : p.afterAbort) p.txq.push_back(t);
            p.afterAbort.clear();
          } else if (p.rxBit == 11) {
            finishRx(p);
          }
        }
        const bool replyDone = !p.awaitingReply || p.rx.size() > p.rxAtSend || now_ - p.awaitStart > 25000;
        if (replyDone) p.awaitingReply = false;
        if (!p.txq.empty() && replyDone && p.rxBit == 0 && (!p.inhibiting || lines_[p.clk].host)) {
          // Request-to-send (also used right after an injected abort).
          p.inhibiting = false;
          lines_[p.clk].host = true;
          p.phase = Port::ReqClkLow;
          p.phaseStart = now_;
          const Port::Tx& t = p.txq.front();
          bool par = OddParityBit(t.b);
          if (t.badParity) par = !par;
          p.txFrame = (uint16_t)(t.b | (par ? 0x100 : 0) | 0x200);  // data, parity, stop
          p.txEdge = 0;
        }
        break;
      }
      case Port::ReqClkLow:
        if (now_ - p.phaseStart >= 110) lines_[p.data].host = true;  // start bit
        if (now_ - p.phaseStart >= 120) {
          lines_[p.clk].host = false;
          p.phase = Port::Bits;
          p.phaseStart = now_;
        }
        break;
      case Port::Bits:
        if (falling) {
          p.txEdge++;
          if (p.txEdge <= 10) {
            // bits 0-7, parity, stop: present the next bit while CLK is low
            lines_[p.data].host = ((p.txFrame >> (p.txEdge - 1)) & 1) == 0;
          } else {
            const bool ack = level(p.data) == 0;
            if (ack) { p.txAcks++; p.sent.push_back(p.txq.front().b); }
            else p.txNoAck++;
            p.phase = Port::WaitRelease;
            p.phaseStart = now_;
          }
        }
        if (p.txEdge == 0 && now_ - p.phaseStart > 15000) {  // device never clocked
          p.txTimeouts++;
          lines_[p.data].host = false;
          p.txq.pop_front();
          p.phase = Port::Idle;
        }
        break;
      case Port::WaitRelease:
        if ((level(p.clk) && level(p.data)) || now_ - p.phaseStart > 5000) {
          p.txq.pop_front();
          p.phase = Port::Idle;
          p.awaitingReply = true;
          p.rxAtSend = p.rx.size();
          p.awaitStart = now_;
        }
        break;
    }
  }

  Line lines_[16];
  uint32_t now_ = 0;
  bool powered_ = true;
};

}  // namespace ps2test
