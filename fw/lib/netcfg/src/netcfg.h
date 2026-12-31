// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <cstddef>
#include <cstdint>

// Wi-Fi station settings that the API can change and the firmware keeps in
// flash: parsing, validation and a fixed byte image with a CRC. Pure C++,
// no Arduino code, so it runs in the host tests.
namespace netcfg {

struct Config {
  char ssid[33];       // 1..32 bytes; empty = no station (build defaults only)
  char password[65];   // "" (open network), 8..63 characters or 64 hex digits
  bool dhcp;
  uint8_t ip[4];       // static settings, used when dhcp is false
  uint8_t mask[4];
  uint8_t gateway[4];
  uint8_t dns[4];      // 0.0.0.0 = use the gateway
  bool bssidSet;
  uint8_t bssid[6];    // pin one access point when several share the SSID
};

void clear(Config& c);
bool equal(const Config& a, const Config& b);

// "192.0.2.50": four decimal numbers 0..255, nothing else.
bool parseIp(const char* s, uint8_t out[4]);
// "AA:BB:CC:DD:EE:FF" (':' or '-' between the six hex pairs).
bool parseMac(const char* s, uint8_t out[6]);
void formatIp(const uint8_t ip[4], char out[16]);
void formatMac(const uint8_t mac[6], char out[18]);

// nullptr when a station can use the settings, else a message for the API.
// An empty SSID is rejected: the API only configures a station.
const char* validate(const Config& c);

// Flash image: "PNC" + version, SSID, password, flags, four addresses, BSSID,
// CRC-32 of everything before it (little endian).
constexpr size_t kBlobSize = 4 + 33 + 65 + 1 + 16 + 6 + 4;
void pack(const Config& c, uint8_t out[kBlobSize]);
// false for an erased, foreign, corrupt or invalid image (out is then cleared).
bool unpack(const uint8_t in[kBlobSize], Config& out);
uint32_t crc32(const uint8_t* data, size_t len);

}  // namespace netcfg
