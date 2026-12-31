// SPDX-License-Identifier: GPL-3.0-or-later
#include "netcfg.h"

#include <cstdio>
#include <cstring>

namespace netcfg {

namespace {

constexpr uint8_t kMagic[4] = {'P', 'N', 'C', 1};  // last byte = image version
constexpr uint8_t kFlagDhcp = 0x01;
constexpr uint8_t kFlagBssid = 0x02;

uint32_t be32(const uint8_t a[4]) {
  return (uint32_t)a[0] << 24 | (uint32_t)a[1] << 16 | (uint32_t)a[2] << 8 | a[3];
}

int hexVal(char ch) {
  if (ch >= '0' && ch <= '9') return ch - '0';
  if (ch >= 'a' && ch <= 'f') return ch - 'a' + 10;
  if (ch >= 'A' && ch <= 'F') return ch - 'A' + 10;
  return -1;
}

size_t boundedLen(const char* s, size_t max) {
  size_t n = 0;
  while (n < max && s[n] != '\0') n++;
  return n;
}

// Prefix length of a contiguous mask, -1 if the ones are not contiguous.
int prefixLen(uint32_t mask) {
  const uint32_t inv = ~mask;
  if ((inv & (inv + 1)) != 0) return -1;
  int n = 0;
  while (mask & 0x80000000u) {
    n++;
    mask <<= 1;
  }
  return n;
}

bool usableUnicast(uint32_t a) {
  const uint8_t first = (uint8_t)(a >> 24);
  return first != 0 && first != 127 && first < 224;
}

}  // namespace

void clear(Config& c) { memset(&c, 0, sizeof c); }

bool equal(const Config& a, const Config& b) {
  return strcmp(a.ssid, b.ssid) == 0 && strcmp(a.password, b.password) == 0 && a.dhcp == b.dhcp &&
         memcmp(a.ip, b.ip, 4) == 0 && memcmp(a.mask, b.mask, 4) == 0 &&
         memcmp(a.gateway, b.gateway, 4) == 0 && memcmp(a.dns, b.dns, 4) == 0 &&
         a.bssidSet == b.bssidSet && (!a.bssidSet || memcmp(a.bssid, b.bssid, 6) == 0);
}

bool parseIp(const char* s, uint8_t out[4]) {
  if (!s) return false;
  uint8_t tmp[4];
  for (int part = 0; part < 4; part++) {
    int digits = 0;
    unsigned v = 0;
    while (*s >= '0' && *s <= '9') {
      v = v * 10 + (unsigned)(*s - '0');
      if (++digits > 3) return false;
      s++;
    }
    if (digits == 0 || v > 255) return false;
    tmp[part] = (uint8_t)v;
    if (part < 3) {
      if (*s != '.') return false;
      s++;
    }
  }
  if (*s != '\0') return false;
  memcpy(out, tmp, 4);
  return true;
}

bool parseMac(const char* s, uint8_t out[6]) {
  if (!s) return false;
  uint8_t tmp[6];
  for (int i = 0; i < 6; i++) {
    const int hi = hexVal(s[0]);
    const int lo = hi < 0 ? -1 : hexVal(s[1]);
    if (lo < 0) return false;
    tmp[i] = (uint8_t)(hi << 4 | lo);
    s += 2;
    if (i < 5) {
      if (*s != ':' && *s != '-') return false;
      s++;
    }
  }
  if (*s != '\0') return false;
  memcpy(out, tmp, 6);
  return true;
}

void formatIp(const uint8_t ip[4], char out[16]) {
  snprintf(out, 16, "%u.%u.%u.%u", ip[0], ip[1], ip[2], ip[3]);
}

void formatMac(const uint8_t mac[6], char out[18]) {
  snprintf(out, 18, "%02X:%02X:%02X:%02X:%02X:%02X", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
}

const char* validate(const Config& c) {
  const size_t ssidLen = boundedLen(c.ssid, sizeof c.ssid);
  if (ssidLen == 0) return "ssid is empty";
  if (ssidLen > 32) return "ssid longer than 32 bytes";
  const size_t pwLen = boundedLen(c.password, sizeof c.password);
  if (pwLen > 64) return "password longer than 64 characters";
  if (pwLen == 64) {
    for (size_t i = 0; i < 64; i++) {
      if (hexVal(c.password[i]) < 0) return "a 64-character password must be 64 hex digits (a raw WPA key)";
    }
  } else if (pwLen != 0 && pwLen < 8) {
    return "password must have 8..63 characters (or be empty for an open network)";
  }
  if (c.bssidSet) {
    static const uint8_t kZero[6] = {0, 0, 0, 0, 0, 0};
    if (memcmp(c.bssid, kZero, 6) == 0 || (c.bssid[0] & 0x01)) return "bssid is not a unicast MAC address";
  }
  if (c.dhcp) return nullptr;

  const uint32_t ip = be32(c.ip), mask = be32(c.mask), gw = be32(c.gateway), dns = be32(c.dns);
  const int prefix = prefixLen(mask);
  if (prefix < 1 || prefix > 30) return "mask must be contiguous, /1../30 (e.g. 255.255.255.0)";
  if (!usableUnicast(ip)) return "ip is not a usable unicast address";
  const uint32_t host = ~mask;
  if ((ip & host) == 0 || (ip & host) == host) return "ip is the network or broadcast address of its subnet";
  if (!usableUnicast(gw)) return "gateway is not a usable unicast address";
  if ((gw & mask) != (ip & mask)) return "gateway is not in the subnet of ip/mask";
  if (gw == ip) return "gateway equals ip";
  if ((gw & host) == 0 || (gw & host) == host) return "gateway is the network or broadcast address";
  if (dns != 0 && !usableUnicast(dns)) return "dns is not a usable unicast address (0.0.0.0 = gateway)";
  return nullptr;
}

uint32_t crc32(const uint8_t* data, size_t len) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < len; i++) {
    crc ^= data[i];
    for (int b = 0; b < 8; b++) crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
  }
  return ~crc;
}

void pack(const Config& c, uint8_t out[kBlobSize]) {
  uint8_t* p = out;
  memcpy(p, kMagic, 4);
  p += 4;
  memset(p, 0, 33);
  memcpy(p, c.ssid, boundedLen(c.ssid, 32));
  p += 33;
  memset(p, 0, 65);
  memcpy(p, c.password, boundedLen(c.password, 64));
  p += 65;
  *p++ = (uint8_t)((c.dhcp ? kFlagDhcp : 0) | (c.bssidSet ? kFlagBssid : 0));
  memcpy(p, c.ip, 4);
  memcpy(p + 4, c.mask, 4);
  memcpy(p + 8, c.gateway, 4);
  memcpy(p + 12, c.dns, 4);
  p += 16;
  if (c.bssidSet) memcpy(p, c.bssid, 6);
  else memset(p, 0, 6);
  p += 6;
  const uint32_t crc = crc32(out, (size_t)(p - out));
  for (int i = 0; i < 4; i++) p[i] = (uint8_t)(crc >> (8 * i));
}

bool unpack(const uint8_t in[kBlobSize], Config& out) {
  clear(out);
  if (memcmp(in, kMagic, 4) != 0) return false;
  const size_t body = kBlobSize - 4;
  const uint32_t stored = (uint32_t)in[body] | (uint32_t)in[body + 1] << 8 |
                          (uint32_t)in[body + 2] << 16 | (uint32_t)in[body + 3] << 24;
  if (crc32(in, body) != stored) return false;
  Config c;
  clear(c);
  const uint8_t* p = in + 4;
  memcpy(c.ssid, p, 32);  // ssid[32] and password[64] stay '\0'
  p += 33;
  memcpy(c.password, p, 64);
  p += 65;
  const uint8_t flags = *p++;
  c.dhcp = (flags & kFlagDhcp) != 0;
  c.bssidSet = (flags & kFlagBssid) != 0;
  memcpy(c.ip, p, 4);
  memcpy(c.mask, p + 4, 4);
  memcpy(c.gateway, p + 8, 4);
  memcpy(c.dns, p + 12, 4);
  p += 16;
  if (c.bssidSet) memcpy(c.bssid, p, 6);
  if (validate(c) != nullptr) return false;
  out = c;
  return true;
}

}  // namespace netcfg
