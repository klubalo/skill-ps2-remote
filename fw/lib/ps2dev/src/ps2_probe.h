// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
// Wiring probe: tells the CLK line of a port from its DATA line by watching
// only the host. The device must keep both lines released while probing.
//
// From an idle bus (both lines high) a host always pulls CLK low first, to
// inhibit the device or as the first step of a request-to-send; it never
// pulls DATA low alone. A line that leaves the idle state alone and stays low
// for kLeadUs is therefore CLK. Lines that fall together (power loss of the
// level shifter's 5 V side) are ignored.
#include <cstdint>

namespace ps2 {

class WiringProbe {
 public:
  enum class Verdict { NoActivity, Undetermined, Ok, Swapped, Ambiguous };
  static constexpr uint32_t kLeadUs = 50;

  // levels: bit 0 = the line configured as CLK, bit 1 = the one configured as DATA.
  void start(uint8_t levels) {
    *this = WiringProbe();
    prev_ = first_ = levels & 3u;
  }

  // Call as often as possible with the current levels and time.
  void sample(uint8_t levels, uint32_t nowUs) {
    levels &= 3u;
    if (levels == prev_) {
      if (solo_ >= 0 && !counted_ && nowUs - soloUs_ >= kLeadUs) {
        leads_[solo_]++;
        counted_ = true;
      }
      return;
    }
    for (int i = 0; i < 2; i++) {
      if (((prev_ >> i) & 1u) && !((levels >> i) & 1u)) falls_[i]++;
    }
    solo_ = -1;
    if (prev_ == 3u && (levels == 1u || levels == 2u)) {
      solo_ = levels == 2u ? 0 : 1;  // the line whose bit is 0 went low alone
      soloUs_ = nowUs;               // fell at or before now: the measured time is a lower bound
      counted_ = false;
    }
    prev_ = levels;
  }

  uint8_t firstLevels() const { return first_; }
  uint8_t levels() const { return prev_; }
  uint32_t falls(int line) const { return falls_[line]; }
  uint32_t leads(int line) const { return leads_[line]; }

  Verdict verdict() const {
    if (!leads_[0] && !leads_[1]) return falls_[0] || falls_[1] ? Verdict::Undetermined : Verdict::NoActivity;
    if (leads_[0] && leads_[1]) return Verdict::Ambiguous;
    return leads_[0] ? Verdict::Ok : Verdict::Swapped;
  }

  static const char* name(Verdict v) {
    switch (v) {
      case Verdict::NoActivity: return "no_activity";
      case Verdict::Undetermined: return "undetermined";
      case Verdict::Ok: return "ok";
      case Verdict::Swapped: return "swapped";
      case Verdict::Ambiguous: return "ambiguous";
    }
    return "?";
  }

 private:
  uint8_t prev_ = 3, first_ = 3;
  int8_t solo_ = -1;
  bool counted_ = false;
  uint32_t soloUs_ = 0;
  uint32_t falls_[2] = {0, 0};
  uint32_t leads_[2] = {0, 0};
};

}  // namespace ps2
