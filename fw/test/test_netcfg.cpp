// SPDX-License-Identifier: GPL-3.0-or-later
// Host-side tests for the stored Wi-Fi settings (lib/netcfg).
#include <cstdio>
#include <cstring>
#include "netcfg.h"

using namespace netcfg;

static int g_fail = 0;
static int g_checks = 0;
#define CHECK(cond, msg)                                       \
  do {                                                         \
    g_checks++;                                                \
    if (!(cond)) {                                             \
      printf("  FAIL: %s (%s:%d)\n", msg, __FILE__, __LINE__); \
      g_fail++;                                                \
    }                                                          \
  } while (0)

static Config staticCfg() {
  Config c;
  clear(c);
  strcpy(c.ssid, "my-wifi");
  strcpy(c.password, "secret123");
  c.dhcp = false;
  parseIp("192.0.2.50", c.ip);
  parseIp("255.255.255.0", c.mask);
  parseIp("192.0.2.1", c.gateway);
  return c;
}

static void testParse() {
  printf("parse/format\n");
  uint8_t ip[4] = {9, 9, 9, 9};
  CHECK(parseIp("192.0.2.105", ip) && ip[0] == 192 && ip[3] == 105, "plain address");
  CHECK(parseIp("0.0.0.0", ip) && ip[0] == 0, "zeros");
  const char* bad[] = {"", "1.2.3", "1.2.3.4.5", "256.1.1.1", "1..2.3", "1.2.3.4 ", " 1.2.3.4",
                       "a.b.c.d", "1.2.3.0004", "-1.2.3.4", "1.2.3.4/24"};
  for (const char* s : bad) {
    uint8_t keep[4] = {7, 7, 7, 7};
    CHECK(!parseIp(s, keep) && keep[0] == 7, s);
  }
  CHECK(!parseIp(nullptr, ip), "null");
  char buf[18];
  const uint8_t a[4] = {198, 51, 100, 7};
  formatIp(a, buf);
  CHECK(strcmp(buf, "198.51.100.7") == 0, "formatIp");

  uint8_t mac[6];
  CHECK(parseMac("02:12:34:ab:cd:ef", mac) && mac[0] == 0x02 && mac[5] == 0xEF, "mac with ':'");
  CHECK(parseMac("02-12-34-ab-cd-ef", mac) && mac[3] == 0xAB, "mac with '-'");
  CHECK(!parseMac("02:12:34:AB:CD", mac), "short mac");
  CHECK(!parseMac("02:12:34:AB:CD:EF:00", mac), "long mac");
  CHECK(!parseMac("021234ABCDEF", mac), "no separators");
  CHECK(!parseMac("G2:12:34:AB:CD:EF", mac), "not hex");
  formatMac(mac, buf);
  CHECK(strcmp(buf, "02:12:34:AB:CD:EF") == 0, "formatMac");
}

static void testValidate() {
  printf("validate\n");
  Config c = staticCfg();
  CHECK(validate(c) == nullptr, "good static settings");
  c.dhcp = true;
  memset(c.ip, 0, 4);
  CHECK(validate(c) == nullptr, "dhcp ignores the static fields");

  c = staticCfg();
  c.ssid[0] = '\0';
  CHECK(validate(c) != nullptr, "empty ssid");
  c = staticCfg();
  memset(c.ssid, 'x', 32);
  c.ssid[32] = '\0';
  CHECK(validate(c) == nullptr, "32-byte ssid");

  c = staticCfg();
  strcpy(c.password, "short");
  CHECK(validate(c) != nullptr, "7-char password");
  strcpy(c.password, "");
  CHECK(validate(c) == nullptr, "open network");
  memset(c.password, 'a', 63);
  c.password[63] = '\0';
  CHECK(validate(c) == nullptr, "63-char passphrase");
  memset(c.password, 'f', 64);
  c.password[64] = '\0';
  CHECK(validate(c) == nullptr, "64 hex digits");
  c.password[10] = 'z';
  CHECK(validate(c) != nullptr, "64 chars, not hex");

  struct Case { const char* ip; const char* mask; const char* gw; const char* dns; bool ok; const char* what; };
  const Case cases[] = {
      {"192.0.2.50", "255.255.255.0", "192.0.2.1", "0.0.0.0", true, "dns 0 = gateway"},
      {"192.0.2.50", "255.255.255.0", "192.0.2.1", "8.8.8.8", true, "explicit dns"},
      {"198.18.2.3", "255.254.0.0", "198.18.0.1", "0.0.0.0", true, "/15"},
      {"192.0.2.50", "255.255.255.252", "192.0.2.49", "0.0.0.0", true, "/30"},
      {"192.0.2.50", "255.255.255.254", "192.0.2.51", "0.0.0.0", false, "/31"},
      {"192.0.2.50", "255.0.255.0", "192.0.2.1", "0.0.0.0", false, "holes in mask"},
      {"192.0.2.50", "0.0.0.0", "192.0.2.1", "0.0.0.0", false, "empty mask"},
      {"192.0.2.0", "255.255.255.0", "192.0.2.1", "0.0.0.0", false, "network address"},
      {"192.0.2.255", "255.255.255.0", "192.0.2.1", "0.0.0.0", false, "broadcast address"},
      {"192.0.2.50", "255.255.255.0", "198.51.100.1", "0.0.0.0", false, "gateway outside subnet"},
      {"192.0.2.50", "255.255.255.0", "192.0.2.50", "0.0.0.0", false, "gateway = ip"},
      {"192.0.2.50", "255.255.255.0", "192.0.2.255", "0.0.0.0", false, "gateway = broadcast"},
      {"0.0.0.0", "255.255.255.0", "192.0.2.1", "0.0.0.0", false, "ip 0.0.0.0"},
      {"127.0.0.5", "255.0.0.0", "127.0.0.1", "0.0.0.0", false, "loopback"},
      {"224.0.0.5", "255.255.255.0", "224.0.0.1", "0.0.0.0", false, "multicast"},
      {"192.0.2.50", "255.255.255.0", "192.0.2.1", "255.255.255.255", false, "dns broadcast"},
  };
  for (const Case& k : cases) {
    c = staticCfg();
    parseIp(k.ip, c.ip);
    parseIp(k.mask, c.mask);
    parseIp(k.gw, c.gateway);
    parseIp(k.dns, c.dns);
    CHECK((validate(c) == nullptr) == k.ok, k.what);
  }

  c = staticCfg();
  c.bssidSet = true;
  parseMac("02:12:34:AB:CD:EF", c.bssid);
  CHECK(validate(c) == nullptr, "unicast bssid");
  parseMac("01:00:5E:00:00:01", c.bssid);
  CHECK(validate(c) != nullptr, "multicast bssid");
  parseMac("00:00:00:00:00:00", c.bssid);
  CHECK(validate(c) != nullptr, "zero bssid");
}

static void testBlob() {
  printf("flash image\n");
  CHECK(crc32(reinterpret_cast<const uint8_t*>("123456789"), 9) == 0xCBF43926u, "CRC-32 check value");

  Config c = staticCfg();
  c.bssidSet = true;
  parseMac("02:12:34:AB:CD:EF", c.bssid);
  parseIp("1.1.1.1", c.dns);
  uint8_t img[kBlobSize];
  pack(c, img);
  Config back;
  CHECK(unpack(img, back), "round trip");
  CHECK(equal(c, back), "round trip keeps every field");

  Config d;
  clear(d);
  strcpy(d.ssid, "x");
  d.dhcp = true;
  CHECK(!equal(c, d), "equal tells settings apart");

  uint8_t erased[kBlobSize];
  memset(erased, 0xFF, sizeof erased);
  CHECK(!unpack(erased, back) && back.ssid[0] == '\0', "erased flash");
  for (size_t i = 0; i < kBlobSize; i += 7) {
    uint8_t bad[kBlobSize];
    memcpy(bad, img, kBlobSize);
    bad[i] ^= 0x10;
    CHECK(!unpack(bad, back), "a flipped bit is detected");
  }
  // A valid CRC over settings that do not validate (e.g. written by a
  // buggy build) is rejected too.
  Config e = staticCfg();
  strcpy(e.password, "short");
  pack(e, img);
  CHECK(!unpack(img, back), "stored settings are validated again");
}

int main() {
  testParse();
  testValidate();
  testBlob();
  if (g_fail) {
    printf("%d of %d checks FAILED\n", g_fail, g_checks);
    return 1;
  }
  printf("ALL TESTS PASSED (%d checks)\n", g_checks);
  return 0;
}
