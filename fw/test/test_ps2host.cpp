// SPDX-License-Identifier: GPL-3.0-or-later
// Host-side tests for the PS/2 device library against the spec-based host
// simulator (host_sim.h). The device code runs unmodified; only the HAL is
// simulated. poll() is called every 1 ms like the firmware's ticker.
#include <cstdio>
#include <functional>
#include <string>
#include <vector>
#include "host_sim.h"
#include "ps2dev.h"
#include "ps2_probe.h"

using namespace ps2;
using namespace ps2test;

static int g_fail = 0;
static int g_checks = 0;
#define CHECK(cond, msg)                                                  \
  do {                                                                    \
    g_checks++;                                                           \
    if (!(cond)) {                                                        \
      printf("  FAIL: %s (%s:%d)\n", msg, __FILE__, __LINE__);            \
      g_fail++;                                                           \
    }                                                                     \
  } while (0)

using Bytes = std::vector<uint8_t>;

static std::string Hex(const Bytes& v) {
  std::string s;
  char buf[4];
  for (uint8_t b : v) {
    snprintf(buf, sizeof buf, "%02X ", b);
    s += buf;
  }
  return s;
}

#define CHECK_BYTES(actual, expected, msg)                                        \
  do {                                                                            \
    const Bytes a_ = (actual), e_ = (expected);                                   \
    CHECK(a_ == e_, msg);                                                         \
    if (a_ != e_) printf("    got [%s] want [%s]\n", Hex(a_).c_str(), Hex(e_).c_str()); \
  } while (0)

constexpr int KB = 0, MS = 1;

struct Rig {
  SimBus bus;
  Ps2Dev dev{bus, SimBus::kKbClk, SimBus::kKbData, SimBus::kMsClk, SimBus::kMsData};

  explicit Rig(bool settle = true) {
    dev.begin(100);
    if (settle) {
      runMs(150);  // BAT: kb AA, mouse AA 00
      bus.kb.rx.clear();
      bus.ms.rx.clear();
    }
  }
  // One 1 ms "ticker" period: poll, then let simulated time catch up.
  void tick() {
    const uint32_t t0 = bus.now();
    dev.poll();
    const uint32_t used = bus.now() - t0;
    if (used < 1000) bus.advance(1000 - used);
  }
  void runMs(uint32_t ms) {
    for (uint32_t i = 0; i < ms; i++) tick();
  }
  bool runUntil(const std::function<bool()>& cond, uint32_t maxMs = 500) {
    for (uint32_t i = 0; i < maxMs; i++) {
      if (cond()) return true;
      tick();
    }
    return cond();
  }
  // Host sends bytes (waiting for each reply like a real host), then runs
  // until the bus has been quiet for a while.
  void host(int p, const Bytes& bytes, uint32_t ms = 60) {
    for (uint8_t b : bytes) bus.send(p, b);
    runMs(ms);
  }
  void mouseInit(bool wheel, bool btn45) {
    host(MS, {0xFF}, 80);
    if (wheel) host(MS, {0xF3, 200, 0xF3, 100, 0xF3, 80, 0xF2});
    if (btn45) host(MS, {0xF3, 200, 0xF3, 200, 0xF3, 80, 0xF2});
    host(MS, {0xF4});
    bus.ms.rx.clear();
  }
};

// Decoded mouse packet.
struct MousePkt {
  int dx, dy, z;
  uint8_t buttons;
  bool overflow, bit3;
};

// id: 0 = 3-byte packets, 3 = wheel (Z = signed byte), 4 = wheel + 4/5.
static std::vector<MousePkt> DecodeMouse(const Bytes& rx, int id) {
  const size_t len = id ? 4 : 3;
  std::vector<MousePkt> out;
  for (size_t i = 0; i + len <= rx.size(); i += len) {
    MousePkt m;
    const uint8_t b0 = rx[i];
    m.dx = (b0 & 0x10) ? (int)rx[i + 1] - 256 : rx[i + 1];
    m.dy = (b0 & 0x20) ? (int)rx[i + 2] - 256 : rx[i + 2];
    m.buttons = b0 & 0x07;
    m.overflow = (b0 & 0xC0) != 0;
    m.bit3 = (b0 & 0x08) != 0;
    m.z = 0;
    const uint8_t z = len == 4 ? rx[i + 3] : 0;
    if (id == 3) {
      m.z = (int8_t)z;
    } else if (id == 4) {
      m.z = (z & 0x08) ? (int)(z & 0x0F) - 16 : (z & 0x0F);
      m.buttons = (uint8_t)(m.buttons | ((z & 0x30) >> 1));
    }
    out.push_back(m);
  }
  return out;
}

// ---------------------------------------------------------------------------

static void testPowerOnBat() {
  printf("power-on BAT\n");
  Rig r(false);
  r.runMs(80);
  CHECK(r.bus.kb.rx.empty() && r.bus.ms.rx.empty(), "no BAT before the delay");
  r.runMs(70);
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xAA}), "keyboard BAT");
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xAA, 0x00}), "mouse BAT + ID");
}

static void testDeviceClocksHostBytes() {
  printf("host->device bytes are clocked by the device and ACKed\n");
  Rig r;
  r.host(KB, {0xFF}, 80);
  CHECK(r.bus.kb.txAcks == 1 && r.bus.kb.txTimeouts == 0, "reset acknowledged at wire level");
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA, 0xAA}), "reset -> FA AA");
  r.bus.kb.rx.clear();
  r.host(KB, {0xF2});
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA, 0xAB, 0x83}), "identify -> FA AB 83");
}

static void testLedsAndParameterHold() {
  printf("ED + parameter, normal traffic held meanwhile\n");
  Rig r;
  r.bus.send(KB, 0xED);
  r.runUntil([&] { return !r.bus.kb.rx.empty(); });
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA}), "ED acked");
  CHECK(r.dev.keyboard().keyDown(Key::A), "key queued");
  r.runMs(10);  // host is slow to send the parameter
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA}), "no scancode between command and parameter");
  r.host(KB, {0x07});
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA, 0xFA, 0x1C}), "parameter acked, then the key");
  CHECK(r.dev.keyboard().capsLockLed() && r.dev.keyboard().numLockLed() && r.dev.keyboard().scrollLockLed(), "LEDs set");
}

static void testScanSetQueryAndNewCommandCancelsParameter() {
  printf("F0 00 query, command instead of parameter\n");
  Rig r;
  r.host(KB, {0xF0, 0x00});
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA, 0xFA, 0x02}), "scan set query -> FA FA 02");
  r.bus.kb.rx.clear();
  r.host(KB, {0xED, 0xF2});
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFA, 0xFA, 0xAB, 0x83}), "F2 after ED is a new command");
}

static void testScancodes() {
  printf("make/break chunks\n");
  Rig r;
  r.dev.keyboard().keyDown(Key::A);
  r.dev.keyboard().keyUp(Key::A);
  r.dev.keyboard().keyDown(Key::RIGHT);
  r.dev.keyboard().keyUp(Key::RIGHT);
  r.dev.keyboard().keyDown(Key::PAUSE);
  r.dev.keyboard().keyUp(Key::PAUSE);
  r.runMs(120);  // 6 chunks, >= 10 ms apart
  CHECK_BYTES(r.bus.kb.rx,
              Bytes({0x1C, 0xF0, 0x1C, 0xE0, 0x74, 0xE0, 0xF0, 0x74, 0xE1, 0x14, 0x77, 0xE1, 0xF0, 0x14, 0xF0, 0x77}),
              "A, Right, Pause");
  CHECK(r.dev.keyboard().idle(), "queue drained");
  CHECK(r.dev.keyboard().device().stats().events == 5, "5 events counted (Pause has no break), BAT not");
}

static void testKeyEventGap() {
  printf("make and break >= event gap apart, bytes of a chunk back to back\n");
  Rig r;
  r.bus.kb.rxUs.clear();
  r.dev.keyboard().keyDown(Key::A);
  r.dev.keyboard().keyUp(Key::A);
  r.dev.keyboard().keyDown(Key::B);
  r.runMs(80);
  const auto& t = r.bus.kb.rxUs;
  CHECK_BYTES(r.bus.kb.rx, Bytes({0x1C, 0xF0, 0x1C, 0x32}), "A tap, B down");
  if (t.size() == 4) {
    // byte end times; a frame lasts ~1 ms, so start-to-start = end-to-end
    CHECK(t[1] - t[0] >= 10000 + 1000, "break starts >= 10 ms after the make ended");
    CHECK(t[2] - t[1] < 3000, "F0 1C sent back to back");
    CHECK(t[3] - t[2] >= 10000 + 1000, "next make >= 10 ms after the break ended");
  }
  r.dev.keyboard().setEventGapMs(0);
  r.bus.kb.rx.clear();
  r.bus.kb.rxUs.clear();
  r.dev.keyboard().keyUp(Key::B);
  r.dev.keyboard().keyDown(Key::C);
  r.runMs(20);
  CHECK(r.bus.kb.rx.size() == 3 && r.bus.kb.rxUs[2] - r.bus.kb.rxUs[1] < 3000, "gap 0: back to back");
}

static void test8042InhibitAfterEachByte() {
  printf("8042-style inhibit after every byte keeps the order\n");
  Rig r;
  r.bus.kb.inhibitAfterByteUs = 3000;
  for (Key k : {Key::A, Key::B, Key::LSHIFT, Key::C}) {
    r.dev.keyboard().keyDown(k);
    r.dev.keyboard().keyUp(k);
  }
  r.runMs(200);
  CHECK_BYTES(r.bus.kb.rx,
              Bytes({0x1C, 0xF0, 0x1C, 0x32, 0xF0, 0x32, 0x12, 0xF0, 0x12, 0x21, 0xF0, 0x21}),
              "exact order with inhibits");
  CHECK(r.dev.keyboard().device().stats().txAborts == 0, "inhibit between bytes is not an abort");
  CHECK(r.dev.keyboard().device().stats().stalls == 0, "3 ms inhibits are no stall");
  CHECK(r.bus.kb.rxErrors == 0, "no framing/parity errors at the host");
}

static void testHostStall() {
  printf("host holding the bus >= 100 ms with data pending = a stall\n");
  Rig r;
  r.bus.kb.inhibitAfterByteUs = 150000;  // a converter that hangs after each byte
  r.dev.keyboard().keyDown(Key::A);
  r.dev.keyboard().keyUp(Key::A);
  r.runMs(600);
  const auto& st = r.dev.keyboard().device().stats();
  CHECK_BYTES(r.bus.kb.rx, Bytes({0x1C, 0xF0, 0x1C}), "everything still delivered, in order");
  // after 1C (break pending) and after F0 (rest of the chunk pending); not after the last byte
  CHECK(st.stalls == 2, "two stalls counted");
  CHECK(st.stallMsMax >= 135 && st.stallMsMax <= 151, "longest stall ~140-150 ms");
  CHECK(st.events == 2 && st.txAborts == 0, "events counted, no aborts");
  r.bus.kb.inhibitAfterByteUs = 0;
  r.dev.keyboard().keyDown(Key::B);
  r.runMs(50);
  CHECK(st.stalls == 2, "no stall without a hold");
}

static void testAbortRetransmitsChunk() {
  printf("abort mid-chunk -> whole chunk retransmitted\n");
  Rig r;
  r.bus.kb.abortByte = 1;  // during the 2nd byte (F0) of E0 F0 74
  r.bus.kb.abortBit = 5;
  r.bus.kb.abortHoldUs = 300;
  r.dev.keyboard().keyUp(Key::RIGHT);
  r.runMs(30);
  CHECK(r.bus.kb.aborts == 1, "abort injected");
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xE0, 0xE0, 0xF0, 0x74}), "E0 [abort] E0 F0 74");
  CHECK(r.dev.keyboard().device().stats().txAborts == 1, "device saw the abort");
}

static void testAbortWithCommand() {
  printf("abort + host command: reply first, then the chunk\n");
  Rig r;
  r.bus.kb.abortByte = 1;
  r.bus.kb.abortBit = 4;
  r.bus.kb.abortHoldUs = 200;
  r.bus.kb.afterAbort = {{0xED, false}, {0x02, false}};
  r.dev.keyboard().keyUp(Key::RIGHT);
  r.runMs(60);
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xE0, 0xFA, 0xFA, 0xE0, 0xF0, 0x74}), "E0 [abort] FA FA E0 F0 74");
  CHECK(r.dev.keyboard().numLockLed(), "LED command applied");
}

static void testParityErrorAndResend() {
  printf("host parity error -> FE; host FE -> last byte again\n");
  Rig r;
  r.bus.send(KB, 0xF2, true);
  r.runMs(40);
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xFE}), "bad parity answered with FE");
  CHECK(r.dev.keyboard().device().stats().rxParityErrors == 1, "parity error counted");
  r.bus.kb.rx.clear();
  r.host(KB, {0xEE});
  r.host(KB, {0xFE});
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xEE, 0xEE}), "echo, then resent");
}

static void testHostPowerCycle() {
  printf("host power off/on\n");
  Rig r;
  r.dev.hostPowerOff();
  CHECK(!r.dev.keyboard().keyDown(Key::A), "no keys while the host is off");
  r.bus.send(KB, 0xFF);
  r.runMs(40);
  CHECK(r.bus.kb.txTimeouts == 1 && r.bus.kb.rx.empty(), "bus ignored while off");
  r.dev.hostPowerOn(50);
  r.runMs(100);
  CHECK_BYTES(r.bus.kb.rx, Bytes({0xAA}), "BAT after power-on");
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xAA, 0x00}), "mouse BAT after power-on");
}

static void testMouseInitAndProbe() {
  printf("mouse reset + wheel/5-button extension probing\n");
  Rig r;
  r.host(MS, {0xFF}, 80);
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0xAA, 0x00}), "reset -> FA AA 00");
  r.bus.ms.rx.clear();
  r.host(MS, {0xF3, 200, 0xF3, 100, 0xF3, 80, 0xF2});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0xFA, 0xFA, 0xFA, 0xFA, 0xFA, 0xFA, 0x03}), "wheel knock -> ID 03");
  r.bus.ms.rx.clear();
  r.host(MS, {0xF3, 200, 0xF3, 200, 0xF3, 80, 0xF2});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0xFA, 0xFA, 0xFA, 0xFA, 0xFA, 0xFA, 0x04}), "5-button knock -> ID 04");
  r.bus.ms.rx.clear();
  r.host(MS, {0xF2});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0x04}), "plain F2 keeps the ID");

  // PS2-04H converter (seen on the bench): both knocks back to back, one F2.
  Rig c;
  c.host(MS, {0xFF}, 80);
  c.host(MS, {0xF3, 200, 0xF3, 100, 0xF3, 80, 0xF3, 200, 0xF3, 200, 0xF3, 80, 0xF2}, 120);
  CHECK(!c.bus.ms.rx.empty() && c.bus.ms.rx.back() == 0x04, "back-to-back knocks, single F2 -> ID 04");
}

static void testMouseGateAndInvalidRate() {
  printf("mouse reporting gate, invalid sample rate\n");
  Rig r;
  CHECK(!r.dev.mouse().move(10, 0, 0), "move rejected before F4");
  r.host(MS, {0xF3, 7});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0xFE}), "invalid rate -> FE");
  r.bus.ms.rx.clear();
  r.host(MS, {100});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA}), "valid rate after FE");
  CHECK(r.dev.mouse().sampleRate() == 100, "rate applied");
}

static void testMouseLargeMoveSplit() {
  printf("large moves split into +-127 packets\n");
  Rig r;
  r.mouseInit(false, false);
  CHECK(r.dev.mouse().move(300, -200, 0), "move accepted");
  r.runMs(100);
  const auto pk = DecodeMouse(r.bus.ms.rx, 0);
  int sx = 0, sy = 0;
  bool ok = true;
  for (const auto& m : pk) {
    sx += m.dx;
    sy += m.dy;
    if (m.overflow || !m.bit3 || m.dx > 127 || m.dx < -127 || m.dy > 127 || m.dy < -127) ok = false;
  }
  CHECK(pk.size() == 3, "three packets");
  CHECK(sx == 300 && sy == -200, "nothing lost");
  CHECK(ok, "no overflow bits, values within +-127, bit 3 set");
  CHECK(r.dev.mouse().idle(), "mouse idle after the move");
}

static void testMouseWheel() {
  printf("wheel sign and 4-bit range\n");
  Rig r;
  r.mouseInit(true, false);
  r.dev.mouse().move(0, 0, 2);  // scroll up
  r.runMs(40);
  auto pk = DecodeMouse(r.bus.ms.rx, 3);
  CHECK(pk.size() == 1 && pk[0].z == -2, "ID 3: scroll up = negative Z");
  Rig r2;
  r2.mouseInit(true, true);
  r2.dev.mouse().move(0, 0, -10);  // scroll down 10
  r2.runMs(60);
  pk = DecodeMouse(r2.bus.ms.rx, 4);
  int sz = 0;
  bool inRange = true;
  for (const auto& m : pk) {
    sz += m.z;
    if (m.z > 7 || m.z < -8) inRange = false;
  }
  CHECK(sz == 10 && inRange && pk.size() == 2, "ID 4: split into 4-bit steps");
}

static void testMouseButtonsNotLost() {
  printf("fast press/release both reported\n");
  Rig r;
  r.mouseInit(false, false);
  r.dev.mouse().setButton(Ps2Mouse::Button::Left, true);
  r.dev.mouse().setButton(Ps2Mouse::Button::Left, false);
  r.runMs(60);
  const auto pk = DecodeMouse(r.bus.ms.rx, 0);
  CHECK(pk.size() == 2 && pk[0].buttons == 1 && pk[1].buttons == 0, "down packet, then up packet");
}

static void testMouseStatusRemoteWrap() {
  printf("status, remote read, wrap echo\n");
  Rig r;
  r.host(MS, {0xE9});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0x00, 0x02, 100}), "status");
  r.bus.ms.rx.clear();
  r.host(MS, {0xF0});
  r.dev.mouse().move(5, 3, 0);
  r.host(MS, {0xEB});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0xFA, 0x08, 0x05, 0x03}), "remote mode read");
  r.bus.ms.rx.clear();
  r.host(MS, {0xEE, 0x55, 0xFE, 0xEC});
  CHECK_BYTES(r.bus.ms.rx, Bytes({0xFA, 0x55, 0xFE, 0xFA}), "wrap: echo incl. FE, EC leaves");
}

// Samples one simulated port every stepUs while the host works.
static WiringProbe ProbeLines(Rig& r, int clkPin, int dataPin, uint32_t us, uint32_t stepUs) {
  WiringProbe p;
  auto levels = [&] { return (uint8_t)(r.bus.read(clkPin) | (r.bus.read(dataPin) << 1)); };
  p.start(levels());
  for (uint32_t t = 0; t < us; t += stepUs) {
    r.bus.advance(stepUs);
    p.sample(levels(), r.bus.now());
  }
  return p;
}

static void testWiringProbe() {
  printf("wiring probe tells CLK from DATA\n");
  using V = WiringProbe::Verdict;
  {
    Rig r;
    r.dev.hostPowerOff();  // device releases its lines: only the host drives them
    r.bus.send(KB, 0xFF);
    const WiringProbe p = ProbeLines(r, SimBus::kKbClk, SimBus::kKbData, 20000, 3);
    CHECK(p.verdict() == V::Ok, "request-to-send: configured CLK leads");
  }
  {
    Rig r;
    r.dev.hostPowerOff();
    r.bus.send(MS, 0xFF);
    const WiringProbe p = ProbeLines(r, SimBus::kMsData, SimBus::kMsClk, 20000, 7);
    CHECK(p.verdict() == V::Swapped, "request-to-send seen through swapped pins (coarse sampling)");
  }
  {
    Rig r;
    r.dev.hostPowerOff();
    const WiringProbe p = ProbeLines(r, SimBus::kKbClk, SimBus::kKbData, 5000, 3);
    CHECK(p.verdict() == V::NoActivity, "quiet host: no verdict");
  }
  WiringProbe p;
  p.start(3);
  p.sample(2, 100);  // CLK alone ...
  p.sample(0, 110);  // ... DATA 10 us later: both fell together (5 V side lost power)
  p.sample(0, 5000);
  CHECK(p.verdict() == V::Undetermined, "lines falling together are not a lead");
  p.start(3);
  p.sample(2, 0);
  p.sample(2, 200);
  p.sample(3, 300);  // 8042-style inhibit pulse only
  CHECK(p.verdict() == V::Ok && p.leads(0) == 1, "inhibit pulse counts for CLK");
}

int main() {
  testPowerOnBat();
  testDeviceClocksHostBytes();
  testLedsAndParameterHold();
  testScanSetQueryAndNewCommandCancelsParameter();
  testScancodes();
  testKeyEventGap();
  test8042InhibitAfterEachByte();
  testHostStall();
  testAbortRetransmitsChunk();
  testAbortWithCommand();
  testParityErrorAndResend();
  testHostPowerCycle();
  testMouseInitAndProbe();
  testMouseGateAndInvalidRate();
  testMouseLargeMoveSplit();
  testMouseWheel();
  testMouseButtonsNotLost();
  testMouseStatusRemoteWrap();
  testWiringProbe();
  if (g_fail == 0) printf("ALL TESTS PASSED (%d checks)\n", g_checks);
  else printf("%d of %d CHECKS FAILED\n", g_fail, g_checks);
  return g_fail == 0 ? 0 : 1;
}
