// SPDX-License-Identifier: GPL-3.0-or-later
// ESP8266 PS/2 keyboard + mouse emulator with an HTTP JSON API for AI agents.
//
// Timing model: both PS/2 ports are serviced every 1 ms from a Ticker (SYS
// context). That callback also runs whenever the HTTP handlers below wait
// with delay(), so host commands are answered within the PS/2 limits while a
// long request (typing, macros) is in progress. The Ticker and the Arduino
// loop never preempt each other between yield points, so the PS/2 queues
// need no locking.
//
// Every action request returns only after its bytes were delivered to the
// host (or with an error saying why not), so the caller can take a
// screenshot right after the response. See docs/API.md.
//
// The same API is also served on the serial port, one request per line
// ("POST /kb/type {...}"), answered by one line "@<status> <json>".
#include <Arduino.h>
#include <ESP8266WiFi.h>
#include <ESP8266WebServer.h>
#include <ESP8266HTTPUpdateServer.h>
#include <ESP8266mDNS.h>
#include <Ticker.h>
#include <ArduinoJson.h>
#include <ctype.h>
#include "ps2dev.h"
#include "ps2_hal_esp8266.h"
#include "ps2_probe.h"
#include <EEPROM.h>
#include "netcfg.h"

#if __has_include("config.h")
#include "config.h"
#endif

#ifndef PS2_WIFI_SSID
#define PS2_WIFI_SSID ""
#endif
#ifndef PS2_WIFI_PASSWORD
#define PS2_WIFI_PASSWORD ""
#endif
#ifndef PS2_AP_SSID
#define PS2_AP_SSID "PS2EMU"
#endif
#ifndef PS2_AP_PASSWORD
#define PS2_AP_PASSWORD ""  // shorter than 8 characters: no access point at all
#endif
#ifndef PS2_API_TOKEN
#define PS2_API_TOKEN ""  // empty: no authentication (not recommended)
#endif
#ifndef PS2_HTTP_PORT
#define PS2_HTTP_PORT 80
#endif
// Firmware update over Wi-Fi (POST /update, HTTP Basic user "ota", password =
// PS2_API_TOKEN). Never enabled without a token.
#ifndef PS2_OTA
#define PS2_OTA 1
#endif
// 1 = the SDK prints its Wi-Fi state machine on the serial port (diagnostics;
// the lines mix with serial API answers, which the client tolerates).
#ifndef PS2_WIFI_DEBUG
#define PS2_WIFI_DEBUG 0
#endif
#ifndef PS2_MDNS_NAME
#define PS2_MDNS_NAME "ps2emu"
#endif

#ifndef PS2_KB_CLK_PIN
#define PS2_KB_CLK_PIN 5    // D1
#endif
#ifndef PS2_KB_DATA_PIN
#define PS2_KB_DATA_PIN 4   // D2
#endif
#ifndef PS2_MS_CLK_PIN
#define PS2_MS_CLK_PIN 12   // D6
#endif
#ifndef PS2_MS_DATA_PIN
#define PS2_MS_DATA_PIN 14  // D5
#endif

// Activity LED: lit while key events or mouse packets go to the host.
// GPIO2 (D4) is the D1 mini's blue on-board LED, active low; -1 = no LED.
#ifndef PS2_ACTIVITY_LED
#define PS2_ACTIVITY_LED 2
#endif
#ifndef PS2_ACTIVITY_LED_ON
#define PS2_ACTIVITY_LED_ON LOW
#endif
#ifndef PS2_ACTIVITY_LED_MS
#define PS2_ACTIVITY_LED_MS 60      // minimum on time, so one key press is visible
#endif
static_assert(PS2_ACTIVITY_LED < 0 ||
                  (PS2_ACTIVITY_LED != PS2_KB_CLK_PIN && PS2_ACTIVITY_LED != PS2_KB_DATA_PIN &&
                   PS2_ACTIVITY_LED != PS2_MS_CLK_PIN && PS2_ACTIVITY_LED != PS2_MS_DATA_PIN),
              "PS2_ACTIVITY_LED must not be one of the PS/2 pins");

// Host +5 V sensing on A0 (see docs/wiring.md). 0 = assume always powered.
#ifndef PS2_HOST_SENSE
#define PS2_HOST_SENSE 0
#endif
#ifndef PS2_HOST_SENSE_ON
#define PS2_HOST_SENSE_ON 600   // A0 counts; 5 V reads ~950 with a 220k series resistor
#endif
#ifndef PS2_HOST_SENSE_OFF
#define PS2_HOST_SENSE_OFF 400
#endif
// BAT (AA) delays. A real keyboard sends AA 0.3-0.75 s after power-up.
#ifndef PS2_BOOT_BAT_DELAY_MS
#define PS2_BOOT_BAT_DELAY_MS 300      // after ESP start (ESP fed from the PS/2 port)
#endif
// Minimum time between two key events (make/break sequences). PS/2->USB
// converters lose events closer than their 8 ms USB report interval.
#ifndef PS2_KB_EVENT_GAP_MS
#define PS2_KB_EVENT_GAP_MS 12
#endif
#ifndef PS2_POWERON_BAT_DELAY_MS
#define PS2_POWERON_BAT_DELAY_MS 500   // after host power was sensed on A0
#endif

using namespace ps2;

namespace {

constexpr const char* kVersion = "2.3.6";
constexpr uint32_t kQueueWaitMs = 2000;
constexpr uint32_t kDrainWaitMs = 5000;
constexpr size_t kMaxTypeChars = 2000;
constexpr uint32_t kMaxDelayMs = 30000;
constexpr size_t kMaxBatchSteps = 200;
constexpr int32_t kMaxMove = 30000;
constexpr uint32_t kWifiTimeoutMs = 15000;
constexpr uint32_t kNetTrialMs = 30000;      // new Wi-Fi settings must connect within this
constexpr uint32_t kNetApplyDelayMs = 300;   // lets the API answer leave before Wi-Fi drops
constexpr size_t kEepromSize = 256;          // >= netcfg::kBlobSize
static_assert(netcfg::kBlobSize <= kEepromSize, "EEPROM area too small");
constexpr size_t kSerialLineMax = 4096;
constexpr uint32_t kMaxProbeMs = 60000;

Ps2HalEsp8266 hal;
Ps2Dev dev(hal, PS2_KB_CLK_PIN, PS2_KB_DATA_PIN, PS2_MS_CLK_PIN, PS2_MS_DATA_PIN);
ESP8266WebServer server(PS2_HTTP_PORT);
ESP8266HTTPUpdateServer httpUpdater;
Ticker ps2Ticker;

bool hostPowered = true;
int hostAdc = -1;

enum class WifiState { Off, Connecting, Station, AccessPoint };
WifiState wifiState = WifiState::Off;
uint32_t wifiStartMs = 0;
uint32_t wifiConnectMs = 0;  // how long the last station join took (begin -> IP)
bool mdnsStarted = false;
String apPassword;

bool otaEnabled() { return PS2_OTA && wifiState != WifiState::Off && PS2_API_TOKEN[0] != '\0'; }

// ---- Wi-Fi settings (API, stored in flash) -------------------------------------------
// netCfg is in use: from flash when set through the API, else from config.h.
// A change is tried first and saved only once the station connects; if it does
// not within kNetTrialMs, the previous settings return.
netcfg::Config netCfg;
bool netCfgStored = false;
enum class NetChange { None, Pending, Trying, Saved, Reverted, Failed };
NetChange netChange = NetChange::None;
netcfg::Config netCandidate;
netcfg::Config netPrevious;
bool netCandidateIsReset = false;  // success erases the stored settings
uint32_t netChangeMs = 0;
char netChangeError[112] = "";

const char* netChangeName() {
  static const char* const kNames[] = {"none", "pending", "trying", "saved", "reverted", "failed"};
  return kNames[static_cast<int>(netChange)];
}

bool netChangeBusy() { return netChange == NetChange::Pending || netChange == NetChange::Trying; }

void copyStr(char* dst, size_t cap, const char* src) {
  memset(dst, 0, cap);
  strncpy(dst, src, cap - 1);
}

void buildDefaults(netcfg::Config& c) {
  netcfg::clear(c);
  copyStr(c.ssid, sizeof c.ssid, PS2_WIFI_SSID);
  copyStr(c.password, sizeof c.password, PS2_WIFI_PASSWORD);
  c.dhcp = true;
#ifdef PS2_STATIC_IP
  c.dhcp = !(netcfg::parseIp(PS2_STATIC_IP, c.ip) && netcfg::parseIp(PS2_STATIC_SUBNET, c.mask) &&
             netcfg::parseIp(PS2_STATIC_GATEWAY, c.gateway));
#ifdef PS2_STATIC_DNS
  netcfg::parseIp(PS2_STATIC_DNS, c.dns);
#endif
#endif
#ifdef PS2_WIFI_BSSID
  c.bssidSet = netcfg::parseMac(PS2_WIFI_BSSID, c.bssid);
#endif
}

// EEPROM.commit() rewrites one 4 KB flash sector (tens of ms, PS/2 paused).
// Power lost during it leaves a bad CRC: the build defaults are used then.
bool loadNetConfig(netcfg::Config& c) {
  uint8_t img[netcfg::kBlobSize];
  for (size_t i = 0; i < sizeof img; i++) img[i] = EEPROM.read(i);
  return netcfg::unpack(img, c);
}

bool saveNetConfig(const netcfg::Config& c) {
  uint8_t img[netcfg::kBlobSize];
  netcfg::pack(c, img);
  for (size_t i = 0; i < sizeof img; i++) EEPROM.write(i, img[i]);
  return EEPROM.commit();
}

bool eraseNetConfig() {
  for (size_t i = 0; i < netcfg::kBlobSize; i++) EEPROM.write(i, 0xFF);
  return EEPROM.commit();
}

// ---- activity LED --------------------------------------------------------------------

uint32_t ledEvents = 0;
uint32_t ledOffMs = 0;
bool ledLit = false;

// Runs in the 1 ms PS/2 ticker, so it keeps working while a handler blocks.
void serviceLed() {
  if (PS2_ACTIVITY_LED < 0) return;
  const uint32_t n = dev.keyboard().device().stats().events + dev.mouse().device().stats().events;
  const uint32_t now = millis();
  if (n != ledEvents) {
    ledEvents = n;
    ledOffMs = now + PS2_ACTIVITY_LED_MS;
    if (!ledLit) {
      digitalWrite(PS2_ACTIVITY_LED, PS2_ACTIVITY_LED_ON);
      ledLit = true;
    }
  } else if (ledLit && (int32_t)(now - ledOffMs) >= 0) {
    digitalWrite(PS2_ACTIVITY_LED, !PS2_ACTIVITY_LED_ON);
    ledLit = false;
  }
}

// ---- results ----------------------------------------------------------------

struct Status {
  int code;
  const char* err;  // nullptr = success
};
constexpr Status kOk{200, nullptr};
char errBuf[160];

// ---- transport ----------------------------------------------------------------
// Handlers read their body with parseBody() and answer with sendJson(); both
// serve the request in progress, from HTTP or from the serial port.
bool serialReq = false;
const char* serialBody = "";

void sendJson(int code, const String& body) {
  if (serialReq) {
    Serial.printf("@%d ", code);
    Serial.println(body);
  } else {
    server.send(code, "application/json", body);
  }
}

void sendError(int code, const char* msg) {
  JsonDocument doc;
  doc["ok"] = false;
  doc["error"] = msg;
  String out;
  serializeJson(doc, out);
  sendJson(code, out);
}

// Waits while letting Wi-Fi and the PS/2 ticker run. False on timeout.
template <class F>
bool waitUntil(F cond, uint32_t timeoutMs) {
  const uint32_t t0 = millis();
  while (!cond()) {
    if (millis() - t0 >= timeoutMs) return false;
    delay(1);
  }
  return true;
}

Status drain() {
  if (!waitUntil([] { return dev.idle(); }, kDrainWaitMs)) {
    return {504, "timeout: the host did not accept all queued data (bus inhibited, host off or not ready)"};
  }
  return kOk;
}

// ---- keyboard ---------------------------------------------------------------

Status kbState() {
  if (!hostPowered) return {409, "host is powered off"};
  if (!dev.keyboard().scanning()) return {409, "keyboard scanning disabled by the host (F5)"};
  return kOk;
}

Status kbKey(Key k, bool down) {
  Status s = kbState();
  if (s.err) return s;
  if (!waitUntil([] { return dev.keyboard().canQueue(1); }, kQueueWaitMs)) {
    return {504, "keyboard queue full: the host is not accepting data (bus inhibited?)"};
  }
  if (down ? dev.keyboard().keyDown(k) : dev.keyboard().keyUp(k)) return kOk;
  s = kbState();
  return s.err ? s : Status{500, "keyboard rejected the key"};
}

bool findKey(const char* name, Key& out) {
  if (!name) return false;
  for (uint8_t i = 0; i < kKeyCount; i++) {
    if (!strcmp(name, kKeyNames[i])) {
      out = static_cast<Key>(i);
      return true;
    }
  }
  return false;
}

Status unknownKey(const char* name) {
  snprintf(errBuf, sizeof errBuf, "unknown key name \"%s\" (see GET /kb/keys)", name ? name : "");
  return {400, errBuf};
}

Status typeText(const char* text, uint32_t charDelayMs) {
  const size_t n = strlen(text);
  if (n > kMaxTypeChars) return {400, "text too long (max 2000 characters per request)"};
  AsciiKey ak;
  for (size_t i = 0; i < n; i++) {  // validate everything before typing anything
    if (!asciiToKey(text[i], ak)) {
      snprintf(errBuf, sizeof errBuf,
               "unsupported character 0x%02X at index %u (US-ASCII printable, \\n, \\t, \\b only)",
               (unsigned)(uint8_t)text[i], (unsigned)i);
      return {400, errBuf};
    }
  }
  bool shiftDown = false;
  Status s = kOk;
  for (size_t i = 0; i < n && !s.err; i++) {
    asciiToKey(text[i], ak);
    bool shift = ak.shift;
    // Host Caps Lock inverts letters; compensate so the text comes out as given.
    if (dev.keyboard().capsLockLed() && isalpha((unsigned char)text[i])) shift = !shift;
    if (shift != shiftDown) {
      s = kbKey(Key::LSHIFT, shift);
      shiftDown = shift;
      if (s.err) break;
    }
    s = kbKey(ak.key, true);
    if (!s.err) s = kbKey(ak.key, false);
    if (!s.err && charDelayMs) {
      s = drain();
      delay(charDelayMs);
    }
  }
  if (shiftDown) {
    const Status s2 = kbKey(Key::LSHIFT, false);
    if (!s.err) s = s2;
  }
  return s;
}

Status hotkey(JsonArray arr, uint32_t holdMs) {
  if (arr.isNull() || arr.size() == 0) return {400, "hotkey requires keys[]"};
  if (arr.size() > 8) return {400, "hotkey: at most 8 keys"};
  Key keys[8];
  uint8_t n = 0;
  for (JsonVariant v : arr) {
    const char* name = v | "";
    if (!findKey(name, keys[n])) return unknownKey(name);
    n++;
  }
  Status s = kOk;
  uint8_t pressed = 0;
  for (; pressed < n; pressed++) {
    s = kbKey(keys[pressed], true);
    if (s.err) break;
  }
  if (!s.err) {
    s = drain();
    delay(holdMs);
  }
  for (int i = (int)pressed - 1; i >= 0; i--) {  // release in reverse order
    const Status s2 = kbKey(keys[i], false);
    if (!s.err) s = s2;
  }
  return s;
}

Status rawBytes(JsonArray arr) {
  if (arr.isNull() || arr.size() == 0) return {400, "raw requires bytes[]"};
  if (arr.size() > 64) return {400, "raw: at most 64 bytes"};
  if (!hostPowered) return {409, "host is powered off"};
  uint8_t buf[8];
  uint8_t n = 0;
  size_t left = arr.size();
  for (JsonVariant v : arr) {
    const int b = v.as<int>();
    if (b < 0 || b > 255) return {400, "raw: byte values must be 0..255"};
    buf[n++] = (uint8_t)b;
    left--;
    if (n == 8 || left == 0) {
      if (!waitUntil([] { return dev.keyboard().canQueue(1); }, kQueueWaitMs)) {
        return {504, "keyboard queue full: the host is not accepting data"};
      }
      if (!dev.keyboard().sendRaw(buf, n)) return {500, "keyboard rejected raw bytes"};
      n = 0;
    }
  }
  return kOk;
}

// ---- mouse --------------------------------------------------------------------

Status msState() {
  if (!hostPowered) return {409, "host is powered off"};
  if (!dev.mouse().reporting()) {
    return {409, "mouse reporting not enabled by the host yet (no F4: PS/2 mouse port or driver not initialized)"};
  }
  return kOk;
}

int32_t clampMove(int32_t v) { return v > kMaxMove ? kMaxMove : (v < -kMaxMove ? -kMaxMove : v); }

// API uses screen coordinates (dy > 0 = down); PS/2 counts use dy > 0 = up.
Status mouseMove(int32_t dx, int32_t dy, int32_t wheel) {
  const Status s = msState();
  if (s.err) return s;
  if (!dev.mouse().move(clampMove(dx), -clampMove(dy), clampMove(wheel))) return {500, "mouse rejected the move"};
  return kOk;
}

bool parseButton(const char* name, Ps2Mouse::Button& b) {
  if (!strcmp(name, "left")) b = Ps2Mouse::Button::Left;
  else if (!strcmp(name, "right")) b = Ps2Mouse::Button::Right;
  else if (!strcmp(name, "middle")) b = Ps2Mouse::Button::Middle;
  else if (!strcmp(name, "btn4")) b = Ps2Mouse::Button::Btn4;
  else if (!strcmp(name, "btn5")) b = Ps2Mouse::Button::Btn5;
  else return false;
  return true;
}

Status mouseButton(Ps2Mouse::Button b, bool down) {
  const Status s = msState();
  if (s.err) return s;
  if (!dev.mouse().setButton(b, down)) return {500, "mouse rejected the button change"};
  return kOk;
}

Status mouseClick(Ps2Mouse::Button b, uint32_t holdMs, int count, uint32_t gapMs) {
  Status s = kOk;
  for (int c = 0; c < count && !s.err; c++) {
    s = mouseButton(b, true);
    if (s.err) break;
    s = drain();
    delay(holdMs);
    const Status s2 = mouseButton(b, false);
    if (!s.err) s = s2;
    if (!s.err) s = drain();
    if (!s.err && c + 1 < count) delay(gapMs);
  }
  return s;
}

Status mouseHome(const char* corner, int32_t dist) {
  int sx, sy;
  if (!strcmp(corner, "top_left")) { sx = -1; sy = -1; }
  else if (!strcmp(corner, "top_right")) { sx = 1; sy = -1; }
  else if (!strcmp(corner, "bottom_left")) { sx = -1; sy = 1; }
  else if (!strcmp(corner, "bottom_right")) { sx = 1; sy = 1; }
  else return {400, "corner must be top_left|top_right|bottom_left|bottom_right"};
  return mouseMove(sx * dist, sy * dist, 0);
}

// ---- actions ------------------------------------------------------------------

// Millisecond argument, clamped to 0..maxMs.
uint32_t msArg(JsonObject a, const char* key, int32_t def, int32_t maxMs) {
  const int32_t v = a[key] | def;
  return (uint32_t)(v < 0 ? 0 : (v > maxMs ? maxMs : v));
}

// Executes one action object and waits until its data is delivered.
Status execAction(JsonObject a) {
  const char* act = a["act"] | "";
  Status s = kOk;
  bool usesKeyboard = false;
  if (!strcmp(act, "kb_down") || !strcmp(act, "kb_up") || !strcmp(act, "kb_tap")) {
    Key k;
    const char* name = a["key"] | "";
    if (!findKey(name, k)) return unknownKey(name);
    usesKeyboard = true;
    if (act[3] == 'd') s = kbKey(k, true);
    else if (act[3] == 'u') s = kbKey(k, false);
    else {
      s = kbKey(k, true);
      if (!s.err) s = kbKey(k, false);
    }
  } else if (!strcmp(act, "type")) {
    usesKeyboard = true;
    s = typeText(a["text"] | "", msArg(a, "char_delay_ms", 0, 1000));
  } else if (!strcmp(act, "hotkey")) {
    usesKeyboard = true;
    s = hotkey(a["keys"], msArg(a, "hold_ms", 50, 5000));
  } else if (!strcmp(act, "raw")) {
    usesKeyboard = true;
    s = rawBytes(a["bytes"]);
  } else if (!strcmp(act, "mouse_move")) {
    s = mouseMove(a["dx"] | 0, a["dy"] | 0, a["wheel"] | 0);
  } else if (!strcmp(act, "mouse_home")) {
    s = mouseHome(a["corner"] | "top_left", clampMove(a["distance"] | 4000));
  } else if (!strcmp(act, "mouse_button") || !strcmp(act, "mouse_click")) {
    Ps2Mouse::Button b;
    if (!parseButton(a["button"] | "left", b)) return {400, "unknown button (left|right|middle|btn4|btn5)"};
    if (act[6] == 'c') {
      const int count = a["count"] | 1;
      if (count < 1 || count > 3) return {400, "count must be 1..3"};
      s = mouseClick(b, msArg(a, "hold_ms", 60, 5000), count, msArg(a, "gap_ms", 80, 5000));
    } else {
      if (a["down"].isNull()) return {400, "mouse_button requires down: true|false"};
      s = mouseButton(b, a["down"] | false);
    }
  } else if (!strcmp(act, "delay")) {
    delay(msArg(a, "ms", 0, kMaxDelayMs));
    return kOk;
  } else {
    return {400, "unknown act (see GET /help)"};
  }
  if (!s.err) s = drain();
  if (!s.err && usesKeyboard && dev.keyboard().device().stats().rxBytes == 0) {
    // Delivered on the wire, but no host ever talked to this keyboard port.
    return {200, "warning: no command from the host seen on the keyboard port since power-up (is it connected?)"};
  }
  return s;
}

void respondStatus(const Status& s, uint32_t t0, JsonDocument& out) {
  const bool ok = s.err == nullptr || s.code == 200;
  out["ok"] = ok;
  out["ms"] = millis() - t0;
  if (s.err) out[ok ? "warning" : "error"] = s.err;
  String body;
  serializeJson(out, body);
  sendJson(ok ? 200 : s.code, body);
}

bool parseBody(JsonDocument& doc) {
  if (serialReq) return serialBody[0] != '\0' && !deserializeJson(doc, serialBody);
  if (!server.hasArg("plain")) return false;
  return !deserializeJson(doc, server.arg("plain"));
}

void handleAction(const char* singleAct) {
  const uint32_t t0 = millis();
  JsonDocument doc;
  if (!parseBody(doc) || !doc.is<JsonObject>()) {
    sendError(400, "expected a JSON object body");
    return;
  }
  if (doc["act"].isNull()) doc["act"] = singleAct;
  const Status s = execAction(doc.as<JsonObject>());
  JsonDocument out;
  respondStatus(s, t0, out);
}

// POST /kb/config {"event_gap_ms":N}: the minimum time between two keyboard events, for measuring
// how fast a host or converter can take input. RAM only: a restart brings PS2_KB_EVENT_GAP_MS back.
void handleKbConfig() {
  JsonDocument doc;
  if (!parseBody(doc) || !doc.is<JsonObject>() || !doc["event_gap_ms"].is<int>()) {
    sendError(400, "expected {\"event_gap_ms\":N} (1..100)");
    return;
  }
  const int v = doc["event_gap_ms"].as<int>();
  if (v < 1 || v > 100) {
    sendError(400, "event_gap_ms must be 1..100");
    return;
  }
  dev.keyboard().setEventGapMs((uint32_t)v);
  JsonDocument out;
  out["ok"] = true;
  out["event_gap_ms"] = dev.keyboard().eventGapMs();
  out["default_ms"] = PS2_KB_EVENT_GAP_MS;
  out["note"] = "RAM only: a restart brings the default back";
  String body;
  serializeJson(out, body);
  sendJson(200, body);
}

void handleBatch() {
  const uint32_t t0 = millis();
  JsonDocument doc;
  if (!parseBody(doc)) {
    sendError(400, "expected a JSON body");
    return;
  }
  JsonArray steps = doc["steps"];
  if (steps.isNull()) {
    sendError(400, "batch requires steps[]");
    return;
  }
  if (steps.size() > kMaxBatchSteps) {
    sendError(400, "batch: at most 200 steps");
    return;
  }
  uint32_t done = 0;
  Status s = kOk;
  for (JsonObject step : steps) {
    s = execAction(step);
    if (s.err && s.code != 200) break;
    done++;
  }
  JsonDocument out;
  out["executed"] = done;
  out["total"] = steps.size();
  if (s.err && s.code != 200) out["failed_step"] = done;
  respondStatus(s, t0, out);
}

// ---- status & catalogue ---------------------------------------------------------

String hexLog(const uint8_t* b, uint8_t n) {
  String s;
  char buf[4];
  for (uint8_t i = 0; i < n; i++) {
    snprintf(buf, sizeof buf, i ? " %02X" : "%02X", b[i]);
    s += buf;
  }
  return s;
}

void addPort(JsonObject o, const Ps2Device& d) {
  const Ps2Stats& st = d.stats();
  o["enabled"] = d.enabled();
  o["queued"] = d.queued();
  o["replies_queued"] = d.queuedReplies();
  o["clk"] = hal.read(d.clkPin());
  o["data"] = hal.read(d.dataPin());
  JsonObject s = o["stats"].to<JsonObject>();
  s["tx_bytes"] = st.txBytes;
  s["rx_bytes"] = st.rxBytes;
  s["tx_aborts"] = st.txAborts;
  s["rx_aborts"] = st.rxAborts;
  s["rx_parity_errors"] = st.rxParityErrors;
  s["rx_framing_errors"] = st.rxFramingErrors;
  s["dropped"] = st.dropped;
  s["events"] = st.events;
  s["stalls"] = st.stalls;
  s["stall_max_ms"] = st.stallMsMax;
  s["stall_ms"] = st.stallMsTotal;
  uint8_t buf[Ps2Device::kLogLen];
  o["host_bytes"] = hexLog(buf, d.hostLog(buf));
  o["sent_bytes"] = hexLog(buf, d.sentLog(buf));
}

const char* wlStatusName(wl_status_t s) {
  switch (s) {
    case WL_IDLE_STATUS: return "idle";
    case WL_NO_SSID_AVAIL: return "no_ssid_avail";
    case WL_SCAN_COMPLETED: return "scan_completed";
    case WL_CONNECTED: return "connected";
    case WL_CONNECT_FAILED: return "connect_failed";
    case WL_CONNECTION_LOST: return "connection_lost";
    case WL_WRONG_PASSWORD: return "wrong_password";
    case WL_DISCONNECTED: return "disconnected";
    default: return "unknown";
  }
}

const char* encName(uint8_t e) {
  switch (e) {
    case ENC_TYPE_NONE: return "open";
    case ENC_TYPE_WEP: return "wep";
    case ENC_TYPE_TKIP: return "wpa_tkip";
    case ENC_TYPE_CCMP: return "wpa2_ccmp";
    case ENC_TYPE_AUTO: return "wpa_wpa2";
    default: return "other";
  }
}

// Networks the ESP can see (2.4 GHz only), strongest first as the SDK returns
// them. Blocks ~2 s; the PS/2 ticker keeps running.
void handleWifiScan() {
  if (wifiState == WifiState::Off) {
    sendError(409, "Wi-Fi is off (no PS2_WIFI_SSID or PS2_AP_PASSWORD in config.h)");
    return;
  }
  const int n = WiFi.scanNetworks(false, true);
  if (n < 0) {
    sendError(500, "scan failed");
    return;
  }
  JsonDocument doc;
  doc["ok"] = true;
  JsonArray a = doc["networks"].to<JsonArray>();
  for (int i = 0; i < n; i++) {
    JsonObject o = a.add<JsonObject>();
    o["ssid"] = WiFi.SSID(i);
    o["bssid"] = WiFi.BSSIDstr(i);
    o["channel"] = WiFi.channel(i);
    o["rssi"] = WiFi.RSSI(i);
    o["enc"] = encName(WiFi.encryptionType(i));
  }
  WiFi.scanDelete();
  String out;
  serializeJson(doc, out);
  sendJson(200, out);
}

// Why the ESP last started (the SDK's reset info): power on, watchdog, exception, a restart
// from the firmware (after an OTA update) or the EN/RST pin. For a crash also the exception cause
// and the addresses, to look up in the firmware's .elf (xtensa-lx106-elf-addr2line).
void addResetInfo(JsonObject r) {
  const rst_info* ri = ESP.getResetInfoPtr();
  r["reason"] = ESP.getResetReason();
  r["code"] = ri->reason;
  if (ri->reason == REASON_EXCEPTION_RST || ri->reason == REASON_SOFT_WDT_RST || ri->reason == REASON_WDT_RST) {
    char buf[11];
    r["exccause"] = ri->exccause;
    snprintf(buf, sizeof buf, "0x%08x", ri->epc1);
    r["epc1"] = buf;
    snprintf(buf, sizeof buf, "0x%08x", ri->excvaddr);
    r["excvaddr"] = buf;
    snprintf(buf, sizeof buf, "0x%08x", ri->depc);
    r["depc"] = buf;
  }
}

void handleStatus() {
  JsonDocument doc;
  doc["ok"] = true;
  doc["version"] = kVersion;
  doc["uptime_s"] = millis() / 1000;
  addResetInfo(doc["reset"].to<JsonObject>());
  doc["auth"] = PS2_API_TOKEN[0] != '\0';
  doc["ota"] = otaEnabled();
  JsonObject w = doc["wifi"].to<JsonObject>();
  static const char* const kModes[] = {"off", "connecting", "sta", "ap"};
  w["mode"] = kModes[static_cast<int>(wifiState)];
  if (wifiState == WifiState::AccessPoint) {
    w["ip"] = WiFi.softAPIP().toString();
    w["ssid"] = PS2_AP_SSID;
  } else if (wifiState != WifiState::Off) {
    w["ip"] = WiFi.localIP().toString();
    w["ssid"] = netCfg.ssid;
    const wl_status_t st = WiFi.status();
    w["status"] = wlStatusName(st);  // the SDK's view, e.g. no_ssid_avail, wrong_password
    if (st == WL_CONNECTED) {
      w["rssi"] = WiFi.RSSI();
      w["bssid"] = WiFi.BSSIDstr();
      w["channel"] = WiFi.channel();
      w["connect_ms"] = wifiConnectMs;
    }
  }
  w["config"] = netCfgStored ? "stored" : "build";
  if (netChange != NetChange::None) {
    w["change"] = netChangeName();
    if (netChangeError[0]) w["change_error"] = netChangeError;
  }

  JsonObject h = doc["host"].to<JsonObject>();
  h["power_sense"] = PS2_HOST_SENSE != 0;
  h["powered"] = hostPowered;
  if (PS2_HOST_SENSE) h["adc"] = hostAdc;

  Ps2Keyboard& kb = dev.keyboard();
  JsonObject k = doc["keyboard"].to<JsonObject>();
  k["scanning"] = kb.scanning();
  k["bat_pending"] = kb.batPending();
  k["event_gap_ms"] = kb.eventGapMs();
  JsonObject leds = k["leds"].to<JsonObject>();
  leds["caps"] = kb.capsLockLed();
  leds["num"] = kb.numLockLed();
  leds["scroll"] = kb.scrollLockLed();
  addPort(k["port"].to<JsonObject>(), kb.device());

  Ps2Mouse& ms = dev.mouse();
  JsonObject m = doc["mouse"].to<JsonObject>();
  m["reporting"] = ms.reporting();
  m["mode"] = ms.modeName();
  m["device_id"] = ms.deviceId();
  m["sample_rate"] = ms.sampleRate();
  m["resolution"] = ms.resolution();
  m["bat_pending"] = ms.batPending();
  addPort(m["port"].to<JsonObject>(), ms.device());

  String s;
  serializeJson(doc, s);
  sendJson(200, s);
}

// ---- wiring probe ---------------------------------------------------------------

String pinLabel(int gpio) {
  static const int8_t kDPin[17] = {3, -1, 4, -1, 2, 1, -1, -1, -1, -1, -1, -1, 6, 7, 5, 8, 0};
  String s;
  if (gpio >= 0 && gpio <= 16 && kDPin[gpio] >= 0) s = String("D") + static_cast<int>(kDPin[gpio]) + " ";
  return s + "(GPIO" + gpio + ")";
}

void addProbePort(JsonObject o, const Ps2Device& d, const WiringProbe& p) {
  const int pins[2] = {d.clkPin(), d.dataPin()};
  const char* names[2] = {"clk", "data"};
  for (int i = 0; i < 2; i++) {
    JsonObject l = o[names[i]].to<JsonObject>();
    l["pin"] = pinLabel(pins[i]);
    l["level_start"] = (p.firstLevels() >> i) & 1u;
    l["level_end"] = (p.levels() >> i) & 1u;
    l["falls"] = p.falls(i);
    l["leads"] = p.leads(i);
  }
  const WiringProbe::Verdict v = p.verdict();
  o["verdict"] = WiringProbe::name(v);
  switch (v) {
    case WiringProbe::Verdict::Ok: o["hint"] = "wiring matches the configuration"; break;
    case WiringProbe::Verdict::Swapped: o["hint"] = "CLK and DATA are swapped: exchange the two pin numbers in config.h (or the wires)"; break;
    case WiringProbe::Verdict::NoActivity: o["hint"] = "the host never touched the lines: plug in or power up the host (USB converter) during the probe"; break;
    case WiringProbe::Verdict::Undetermined: o["hint"] = "lines changed but never from an idle bus: check the 5 V side of the level shifter"; break;
    case WiringProbe::Verdict::Ambiguous: o["hint"] = "both lines led at times: noise or a floating line, check the wiring"; break;
  }
}

// Releases both ports and watches what the host does with the lines alone.
// Bus traffic is lost while probing; the devices then restart with BAT.
void handleProbe() {
  const uint32_t t0 = millis();
  JsonDocument in;
  uint32_t ms = 10000;
  if (parseBody(in) && in.is<JsonObject>()) ms = msArg(in.as<JsonObject>(), "ms", 10000, kMaxProbeMs);
  if (ms < 100) ms = 100;

  dev.hostPowerOff();
  const Ps2Device& kd = dev.keyboard().device();
  const Ps2Device& md = dev.mouse().device();
  auto levels = [](const Ps2Device& d) {
    return (uint8_t)(hal.read(d.clkPin()) | (hal.read(d.dataPin()) << 1));
  };
  WiringProbe kp, mp;
  kp.start(levels(kd));
  mp.start(levels(md));
  uint32_t lastYieldUs = micros();
  while (millis() - t0 < ms) {
    const uint32_t now = micros();
    kp.sample(levels(kd), now);
    mp.sample(levels(md), now);
    if (now - lastYieldUs >= 2000) {  // keep Wi-Fi and the watchdogs alive
      yield();
      lastYieldUs = micros();
    }
  }
  if (hostPowered) dev.hostPowerOn(PS2_POWERON_BAT_DELAY_MS);

  JsonDocument out;
  addProbePort(out["keyboard"].to<JsonObject>(), kd, kp);
  addProbePort(out["mouse"].to<JsonObject>(), md, mp);
  respondStatus(kOk, t0, out);
}

void handleKeys() {
  String s = "[";
  for (uint8_t i = 0; i < kKeyCount; i++) {
    if (i) s += ",";
    s += "\"";
    s += kKeyNames[i];
    s += "\"";
  }
  s += "]";
  sendJson(200, s);
}

void handleHelp() {
  JsonDocument doc;
  doc["ok"] = true;
  doc["service"] = "ESP8266 PS/2 keyboard+mouse emulator";
  doc["version"] = kVersion;
  doc["notes"] = "Actions return after delivery. Mouse uses screen coordinates (dy>0 down, wheel>0 up), relative counts. type = US layout. "
                 "Serial port (115200 8N1): one request per line '<GET|POST> <path> [json]', answer '@<status> <json>', no token.";
  JsonArray eps = doc["endpoints"].to<JsonArray>();
  struct Ep { const char* m; const char* p; const char* d; };
  static const Ep kEps[] = {
      {"GET", "/ping", "liveness probe (no auth)"},
      {"GET", "/status", "host power, LEDs, reporting, port stats, last host bytes"},
      {"GET", "/help", "this catalogue"},
      {"GET", "/kb/keys", "all valid key names"},
      {"POST", "/kb/down", "{\"key\":\"a\"}"},
      {"POST", "/kb/up", "{\"key\":\"a\"}"},
      {"POST", "/kb/tap", "{\"key\":\"return\"}"},
      {"POST", "/kb/type", "{\"text\":\"Hello!\",\"char_delay_ms\":0}"},
      {"POST", "/kb/hotkey", "{\"keys\":[\"lctrl\",\"lalt\",\"delete\"],\"hold_ms\":50}"},
      {"POST", "/kb/raw", "{\"bytes\":[28,240,28]}"},
      {"POST", "/kb/config", "{\"event_gap_ms\":10} minimum time between keyboard events (1..100, RAM only)"},
      {"POST", "/mouse/move", "{\"dx\":10,\"dy\":-5,\"wheel\":1}"},
      {"POST", "/mouse/home", "{\"corner\":\"top_left\",\"distance\":4000}"},
      {"POST", "/mouse/button", "{\"button\":\"left\",\"down\":true}"},
      {"POST", "/mouse/click", "{\"button\":\"left\",\"hold_ms\":60,\"count\":1}"},
      {"POST", "/batch", "{\"steps\":[{\"act\":\"mouse_home\"},{\"act\":\"mouse_move\",\"dx\":200,\"dy\":150},{\"act\":\"mouse_click\"},{\"act\":\"type\",\"text\":\"hi\"}]}"},
      {"GET", "/wifi/scan", "2.4 GHz networks the ESP sees (ssid, bssid, channel, rssi, enc); blocks ~2 s"},
      {"POST", "/probe", "{\"ms\":10000} wiring check: tells CLK from DATA while the host is plugged in or powered up"},
      {"GET", "/wifi/config", "Wi-Fi settings in use (stored or config.h), password never returned, state of the last change"},
      {"POST", "/wifi/config", "{\"ssid\":\"net\",\"password\":\"...\",\"dhcp\":false,\"ip\":\"192.0.2.50\",\"mask\":\"255.255.255.0\","
                               "\"gateway\":\"192.0.2.1\",\"dns\":\"0.0.0.0\",\"bssid\":\"\"} any subset; tried for 30 s, saved to flash "
                               "only if it connects, else the previous settings return"},
      {"POST", "/wifi/config/reset", "erase the stored settings and go back to config.h (same trial)"},
      {"POST", "/update", "firmware update over Wi-Fi when status.ota is true: multipart file upload, HTTP Basic user 'ota' + API token "
                          "(GET = upload form); the ESP restarts"},
  };
  for (const Ep& e : kEps) {
    JsonObject o = eps.add<JsonObject>();
    o["method"] = e.m;
    o["path"] = e.p;
    o["body"] = e.d;
  }
  String s;
  serializeJson(doc, s);
  sendJson(200, s);
}

// ---- Wi-Fi settings API ------------------------------------------------------------

void addNetConfig(JsonObject o, const netcfg::Config& c) {
  char buf[18];
  o["ssid"] = c.ssid;
  o["password_set"] = c.password[0] != '\0';  // the password itself is never returned
  o["dhcp"] = c.dhcp;
  if (!c.dhcp) {
    netcfg::formatIp(c.ip, buf);
    o["ip"] = buf;
    netcfg::formatIp(c.mask, buf);
    o["mask"] = buf;
    netcfg::formatIp(c.gateway, buf);
    o["gateway"] = buf;
    netcfg::formatIp(c.dns, buf);
    o["dns"] = buf;
  }
  if (c.bssidSet) {
    netcfg::formatMac(c.bssid, buf);
    o["bssid"] = buf;
  } else {
    o["bssid"] = "";
  }
}

void sendNetResult(bool changed, const char* note) {
  JsonDocument doc;
  doc["ok"] = true;
  doc["changed"] = changed;
  doc["source"] = netCfgStored ? "stored" : "build";
  if (note) doc["note"] = note;
  String out;
  serializeJson(doc, out);
  sendJson(200, out);
}

void handleWifiConfigGet() {
  JsonDocument doc;
  doc["ok"] = true;
  doc["source"] = netCfgStored ? "stored" : "build";
  addNetConfig(doc["config"].to<JsonObject>(), netCfg);
  JsonObject ch = doc["change"].to<JsonObject>();
  ch["state"] = netChangeName();
  if (netChangeError[0]) ch["error"] = netChangeError;
  String out;
  serializeJson(doc, out);
  sendJson(200, out);
}

void beginNetChange(const netcfg::Config& c, bool isReset) {
  netCandidate = c;
  netCandidateIsReset = isReset;
  netChangeError[0] = '\0';
  netChangeMs = millis();
  netChange = NetChange::Pending;
  JsonDocument doc;
  doc["ok"] = true;
  doc["changed"] = true;
  doc["applying"] = true;
  doc["trial_s"] = kNetTrialMs / 1000;
  char buf[16];
  if (c.ssid[0] == '\0') {
    doc["address"] = "none";
  } else if (c.dhcp) {
    doc["address"] = "dhcp";
  } else {
    netcfg::formatIp(c.ip, buf);
    doc["address"] = buf;
  }
  doc["note"] = "Wi-Fi reconnects now; the settings are saved once it connects, otherwise the previous "
                "ones return after the trial. Follow it with GET /wifi/config.";
  String out;
  serializeJson(doc, out);
  sendJson(200, out);
}

// Absent = keep the current value.
bool ipField(JsonObject in, const char* key, uint8_t out[4]) {
  JsonVariant v = in[key];
  if (v.isNull()) return true;
  const char* str = v.as<const char*>();
  return str && netcfg::parseIp(str, out);
}

void handleWifiConfigSet() {
  if (netChangeBusy()) {
    sendError(409, "a Wi-Fi settings change is in progress (GET /wifi/config)");
    return;
  }
  JsonDocument doc;
  if (!parseBody(doc) || !doc.is<JsonObject>()) {
    sendError(400, "expected a JSON object body");
    return;
  }
  JsonObject in = doc.as<JsonObject>();
  static const char* const kKeys[] = {"ssid", "password", "dhcp", "ip", "mask", "gateway", "dns", "bssid"};
  for (JsonPair kv : in) {
    bool known = false;
    for (const char* k : kKeys) known = known || !strcmp(kv.key().c_str(), k);
    if (!known) {
      snprintf(errBuf, sizeof errBuf, "unknown field \"%s\" (ssid, password, dhcp, ip, mask, gateway, dns, bssid)",
               kv.key().c_str());
      sendError(400, errBuf);
      return;
    }
  }
  netcfg::Config c = netCfg;
  if (!in["ssid"].isNull()) {
    const char* ssid = in["ssid"].as<const char*>();
    if (!ssid || strlen(ssid) > 32) {
      sendError(400, "ssid must be a string of 1..32 bytes");
      return;
    }
    if (strcmp(ssid, c.ssid) != 0 && in["password"].isNull()) {
      sendError(400, "password is required when the ssid changes (\"\" for an open network)");
      return;
    }
    copyStr(c.ssid, sizeof c.ssid, ssid);
  }
  if (!in["password"].isNull()) {
    const char* pw = in["password"].as<const char*>();
    if (!pw || strlen(pw) > 64) {
      sendError(400, "password must be a string of at most 64 characters");
      return;
    }
    copyStr(c.password, sizeof c.password, pw);
  }
  if (!in["dhcp"].isNull()) {
    if (!in["dhcp"].is<bool>()) {
      sendError(400, "dhcp must be true or false");
      return;
    }
    c.dhcp = in["dhcp"].as<bool>();
  }
  if (!ipField(in, "ip", c.ip) || !ipField(in, "mask", c.mask) || !ipField(in, "gateway", c.gateway) ||
      !ipField(in, "dns", c.dns)) {
    sendError(400, "ip, mask, gateway and dns must be dotted addresses like \"192.0.2.50\"");
    return;
  }
  if (!in["bssid"].isNull()) {
    const char* b = in["bssid"].as<const char*>();
    if (b && b[0] == '\0') {
      c.bssidSet = false;
      memset(c.bssid, 0, sizeof c.bssid);
    } else if (b && netcfg::parseMac(b, c.bssid)) {
      c.bssidSet = true;
    } else {
      sendError(400, "bssid must be \"AA:BB:CC:DD:EE:FF\", or \"\" for any access point");
      return;
    }
  }
  const char* err = netcfg::validate(c);
  if (err) {
    snprintf(errBuf, sizeof errBuf, "invalid Wi-Fi settings: %s", err);
    sendError(400, errBuf);
    return;
  }
  if (netcfg::equal(c, netCfg)) {
    if (netCfgStored) {
      sendNetResult(false, "same as the settings in use");
    } else if (saveNetConfig(c)) {
      netCfgStored = true;
      sendNetResult(false, "settings in use saved to flash");
    } else {
      sendError(500, "saving to flash failed");
    }
    return;
  }
  beginNetChange(c, false);
}

void handleWifiConfigReset() {
  if (netChangeBusy()) {
    sendError(409, "a Wi-Fi settings change is in progress (GET /wifi/config)");
    return;
  }
  if (!netCfgStored) {
    sendNetResult(false, "nothing stored: the config.h settings are in use");
    return;
  }
  netcfg::Config c;
  buildDefaults(c);
  if (c.ssid[0] == '\0' && !serialReq) {
    sendError(409, "config.h has no PS2_WIFI_SSID, so a reset would turn the station off: reset over the serial port");
    return;
  }
  if (netcfg::equal(c, netCfg)) {
    if (!eraseNetConfig()) {
      sendError(500, "erasing the flash settings failed");
      return;
    }
    netCfgStored = false;
    sendNetResult(false, "stored settings erased; config.h has the same ones");
    return;
  }
  beginNetChange(c, true);
}

// ---- authentication ---------------------------------------------------------------

bool authorized() {
  if (PS2_API_TOKEN[0] == '\0') return true;
  if (server.header("Authorization") == String("Bearer ") + PS2_API_TOKEN) return true;
  return server.header("X-Auth-Token") == PS2_API_TOKEN;
}

// ---- routes (HTTP and serial) -------------------------------------------------------

struct Route {
  const char* path;
  HTTPMethod method;
  bool auth;  // HTTP only: the serial port needs physical access anyway
  void (*fn)();
};

const Route kRoutes[] = {
    {"/ping", HTTP_GET, false, [] { sendJson(200, "{\"ok\":true}"); }},
    {"/status", HTTP_GET, true, handleStatus},
    {"/help", HTTP_GET, true, handleHelp},
    {"/kb/keys", HTTP_GET, true, handleKeys},
    {"/kb/down", HTTP_POST, true, [] { handleAction("kb_down"); }},
    {"/kb/up", HTTP_POST, true, [] { handleAction("kb_up"); }},
    {"/kb/tap", HTTP_POST, true, [] { handleAction("kb_tap"); }},
    {"/kb/type", HTTP_POST, true, [] { handleAction("type"); }},
    {"/kb/hotkey", HTTP_POST, true, [] { handleAction("hotkey"); }},
    {"/kb/raw", HTTP_POST, true, [] { handleAction("raw"); }},
    {"/kb/config", HTTP_POST, true, handleKbConfig},
    {"/mouse/move", HTTP_POST, true, [] { handleAction("mouse_move"); }},
    {"/mouse/home", HTTP_POST, true, [] { handleAction("mouse_home"); }},
    {"/mouse/button", HTTP_POST, true, [] { handleAction("mouse_button"); }},
    {"/mouse/click", HTTP_POST, true, [] { handleAction("mouse_click"); }},
    {"/batch", HTTP_POST, true, handleBatch},
    {"/probe", HTTP_POST, true, handleProbe},
    {"/wifi/scan", HTTP_GET, true, handleWifiScan},
    {"/wifi/config", HTTP_GET, true, handleWifiConfigGet},
    {"/wifi/config", HTTP_POST, true, handleWifiConfigSet},
    {"/wifi/config/reset", HTTP_POST, true, handleWifiConfigReset},
};

void registerHttpRoutes() {
  for (const Route& r : kRoutes) {
    const Route* rp = &r;
    server.on(r.path, r.method, [rp]() {
      if (rp->auth && !authorized()) {
        sendError(401, "unauthorized: send 'Authorization: Bearer <token>'");
        return;
      }
      rp->fn();
    });
  }
  server.onNotFound([] { sendError(404, "not found (see GET /help)"); });
}

// ---- serial console ---------------------------------------------------------------

char lineBuf[kSerialLineMax];
size_t lineLen = 0;
bool lineOverflow = false;

void serialError(int code, const char* msg) {
  serialReq = true;
  sendError(code, msg);
  serialReq = false;
}

// "<GET|POST> <path> [json body]"
void handleSerialLine(char* line) {
  while (*line == ' ') line++;
  char* path = strchr(line, ' ');
  if (!path) {
    serialError(400, "expected '<GET|POST> <path> [json]'");
    return;
  }
  *path++ = '\0';
  while (*path == ' ') path++;
  char* body = strchr(path, ' ');
  if (body) {
    *body++ = '\0';
    while (*body == ' ') body++;
  } else {
    body = path + strlen(path);
  }
  HTTPMethod method;
  if (!strcmp(line, "GET")) method = HTTP_GET;
  else if (!strcmp(line, "POST")) method = HTTP_POST;
  else {
    serialError(405, "method must be GET or POST");
    return;
  }
  for (const Route& r : kRoutes) {
    if (r.method == method && !strcmp(r.path, path)) {
      serialReq = true;
      serialBody = body;
      r.fn();
      serialReq = false;
      serialBody = "";
      return;
    }
  }
  serialError(404, "not found (see GET /help)");
}

void serviceSerial() {
  while (Serial.available() > 0) {
    const int c = Serial.read();
    if (c == '\n') {
      if (lineOverflow) {
        serialError(413, "line too long (max 4095 bytes)");
      } else if (lineLen) {
        lineBuf[lineLen] = '\0';
        handleSerialLine(lineBuf);
      }
      lineLen = 0;
      lineOverflow = false;
      return;  // one request per loop pass keeps HTTP serviced
    }
    if (c == '\r') continue;
    if (lineLen < kSerialLineMax - 1) lineBuf[lineLen++] = static_cast<char>(c);
    else lineOverflow = true;
  }
}

// ---- Wi-Fi ----------------------------------------------------------------------------

void startMdns() {
  if (!mdnsStarted && MDNS.begin(PS2_MDNS_NAME)) {
    MDNS.addService("http", "tcp", PS2_HTTP_PORT);
    mdnsStarted = true;
  }
}

// Only with a configured password: a default derived from the chip id could be
// computed by anyone in range from the AP's BSSID (same MAC bytes).
bool apAllowed() { return strlen(PS2_AP_PASSWORD) >= 8; }

void startAp() {
  WiFi.disconnect();
  WiFi.mode(WIFI_AP);
  WiFi.softAP(PS2_AP_SSID, PS2_AP_PASSWORD);
  wifiState = WifiState::AccessPoint;
  Serial.printf("AP \"%s\" IP %s\n", PS2_AP_SSID, WiFi.softAPIP().toString().c_str());
  startMdns();
}

// Station with the given settings; empty SSID = access point (if allowed) or off.
// dropOld: leave the current network first (a settings change). Not at boot:
// a disconnect there delayed the first join by ~15 s.
void applyNetConfig(const netcfg::Config& c, bool dropOld) {
  WiFi.persistent(false);
  if (c.ssid[0] == '\0') {
    if (apAllowed()) {
      startAp();
      WiFi.setSleepMode(WIFI_NONE_SLEEP);  // after mode(), see below
    } else {
      WiFi.mode(WIFI_OFF);  // also overrides credentials an older firmware left in flash
      wifiState = WifiState::Off;
      Serial.println("Wi-Fi off (no SSID and no PS2_AP_PASSWORD): serial API only");
    }
    return;
  }
  if (dropOld) {
    // Deauth and station off, so the access point drops the old session.
    WiFi.disconnect(true);
    delay(10);
  }
  // Station mode first: mode() wakes the radio from the core's boot-time
  // forced sleep, and the sleep type set below must not be in place before.
  WiFi.mode(WIFI_STA);
  WiFi.setSleepMode(WIFI_NONE_SLEEP);  // low HTTP latency
  WiFi.hostname(PS2_MDNS_NAME);
  if (c.dhcp) {
    WiFi.config(IPAddress(0, 0, 0, 0), IPAddress(0, 0, 0, 0), IPAddress(0, 0, 0, 0));  // DHCP
  } else {
    static const uint8_t kZero[4] = {0, 0, 0, 0};
    const uint8_t* dns = memcmp(c.dns, kZero, 4) ? c.dns : c.gateway;
    WiFi.config(IPAddress(c.ip), IPAddress(c.gateway), IPAddress(c.mask), IPAddress(dns));
  }
  WiFi.begin(c.ssid, c.password, 0, c.bssidSet ? c.bssid : nullptr);
  wifiState = WifiState::Connecting;
  wifiStartMs = millis();
}

void startWifi() {
  netCfgStored = loadNetConfig(netCfg);
  if (!netCfgStored) buildDefaults(netCfg);
  Serial.printf("Wi-Fi settings from %s\n", netCfgStored ? "flash (set through the API)" : "config.h");
  applyNetConfig(netCfg, false);
}

void serviceNetChange() {
  if (netChange != NetChange::Pending || millis() - netChangeMs < kNetApplyDelayMs) return;
  netPrevious = netCfg;
  netCfg = netCandidate;
  if (netCfg.ssid[0] == '\0') {  // reset to "no station" (serial only): nothing to try
    netCfgStored = !eraseNetConfig();
    netChange = netCfgStored ? NetChange::Failed : NetChange::Saved;
    if (netCfgStored) copyStr(netChangeError, sizeof netChangeError, "erasing the flash settings failed");
    applyNetConfig(netCfg, true);
    return;
  }
  Serial.printf("Wi-Fi: trying new settings for up to %lu s\n", (unsigned long)(kNetTrialMs / 1000));
  netChange = NetChange::Trying;
  netChangeMs = millis();
  applyNetConfig(netCfg, true);
}

void serviceWifi() {
  serviceNetChange();
  if (wifiState == WifiState::Connecting) {
    if (WiFi.status() == WL_CONNECTED) {
      wifiState = WifiState::Station;
      wifiConnectMs = millis() - wifiStartMs;
      Serial.printf("WiFi STA IP %s after %lu ms\n", WiFi.localIP().toString().c_str(),
                    (unsigned long)wifiConnectMs);
      startMdns();
      if (netChange == NetChange::Trying) {
        const bool ok = netCandidateIsReset ? eraseNetConfig() : saveNetConfig(netCfg);
        if (ok) {
          netCfgStored = !netCandidateIsReset;
          netChange = NetChange::Saved;
        } else {
          netChange = NetChange::Failed;
          copyStr(netChangeError, sizeof netChangeError, "connected, but writing the flash failed: not saved");
        }
        Serial.printf("Wi-Fi: new settings %s\n", ok ? "saved" : "NOT saved (flash write failed)");
      }
    } else if (netChange == NetChange::Trying && millis() - netChangeMs > kNetTrialMs) {
      snprintf(netChangeError, sizeof netChangeError,
               "no connection within %lu s (last state %s); previous settings restored",
               (unsigned long)(kNetTrialMs / 1000), wlStatusName(WiFi.status()));
      Serial.printf("Wi-Fi: %s\n", netChangeError);
      netChange = NetChange::Reverted;
      netCfg = netPrevious;
      applyNetConfig(netCfg, true);
    } else if (netChange != NetChange::Trying && apAllowed() && millis() - wifiStartMs > kWifiTimeoutMs) {
      startAp();  // without an AP password the station keeps retrying
    }
  }
  if (mdnsStarted) MDNS.update();
}

// ---- host power sensing ----------------------------------------------------------

#if PS2_HOST_SENSE
uint32_t lastSenseMs = 0;
uint8_t senseVotes = 0;

void senseHost(bool initial) {
  hostAdc = analogRead(A0);
  const bool on = hostPowered ? hostAdc > PS2_HOST_SENSE_OFF : hostAdc >= PS2_HOST_SENSE_ON;
  if (!initial) {
    if (on == hostPowered) {
      senseVotes = 0;
      return;
    }
    if (++senseVotes < 2) return;  // two consecutive samples
  }
  senseVotes = 0;
  if (on == hostPowered && !initial) return;
  hostPowered = on;
  if (on) dev.hostPowerOn(initial ? PS2_BOOT_BAT_DELAY_MS : PS2_POWERON_BAT_DELAY_MS);
  else dev.hostPowerOff();
  Serial.printf("host power %s (A0=%d)\n", on ? "on" : "off", hostAdc);
}
#endif

}  // namespace

void setup() {
  // PS/2 first: lines released and BAT scheduled before anything slow runs.
  dev.keyboard().setEventGapMs(PS2_KB_EVENT_GAP_MS);
  dev.begin(PS2_BOOT_BAT_DELAY_MS);
#if PS2_HOST_SENSE
  hostPowered = false;
  senseHost(true);
#endif
  if (PS2_ACTIVITY_LED >= 0) {
    digitalWrite(PS2_ACTIVITY_LED, !PS2_ACTIVITY_LED_ON);  // off; GPIO2 must stay high at reset anyway
    pinMode(PS2_ACTIVITY_LED, OUTPUT);
  }
  ps2Ticker.attach_ms(1, [] {
    dev.poll();
    serviceLed();
  });

  Serial.setRxBufferSize(1024);
  Serial.begin(115200);
  if (PS2_WIFI_DEBUG) Serial.setDebugOutput(true);
  Serial.printf("\nPS2 emulator %s, PS/2 live at %lu ms, reset: %s\n", kVersion, (unsigned long)millis(),
                ESP.getResetReason().c_str());

  EEPROM.begin(kEepromSize);
  startWifi();
  if (wifiState != WifiState::Off && PS2_API_TOKEN[0] == '\0') {
    Serial.println("WARNING: PS2_API_TOKEN empty, the Wi-Fi API is unauthenticated");
  }

  server.collectHeaders("Authorization", "X-Auth-Token");
  registerHttpRoutes();
  if (PS2_OTA && PS2_API_TOKEN[0] != '\0') {  // also when Wi-Fi is configured later
    httpUpdater.setup(&server, "/update", "ota", PS2_API_TOKEN);
    Serial.println("OTA: POST /update (HTTP Basic user 'ota', password = API token)");
  }
  // Nagle off: the web server writes the header and the body separately, and the body
  // waited ~50 ms for the PC's delayed ACK of the header (60-90 ms per request).
  server.getServer().setNoDelay(true);
  server.begin();
  Serial.println("serial API ready: '<GET|POST> <path> [json]' per line, e.g. GET /status");
}

void loop() {
  serviceSerial();
  if (wifiState != WifiState::Off) server.handleClient();
  serviceWifi();  // also applies settings sent over the serial port while Wi-Fi is off
#if PS2_HOST_SENSE
  if (millis() - lastSenseMs >= 100) {  // ADC reads disturb Wi-Fi if done too often
    lastSenseMs = millis();
    senseHost(false);
  }
#endif
}
