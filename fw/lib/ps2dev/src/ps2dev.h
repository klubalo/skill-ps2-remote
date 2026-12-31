// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once
#include <cstdint>
#include "ps2_keyboard.h"
#include "ps2_mouse.h"
#include "scancode2.h"

namespace ps2 {

// Convenience facade: one object owns both devices (keyboard port and mouse
// port, each with its own CLK/DATA pin pair).
class Ps2Dev {
 public:
  Ps2Dev(Ps2Hal& hal, int kbClk, int kbData, int mouseClk, int mouseData)
      : keyboard_(hal, kbClk, kbData), mouse_(hal, mouseClk, mouseData) {}

  // Releases all lines; both devices send BAT after batDelayMs.
  void begin(uint32_t batDelayMs) {
    keyboard_.begin(batDelayMs);
    mouse_.begin(batDelayMs);
  }

  // Services both ports. Call every 1-2 ms from one context (see Ps2Device).
  void poll() {
    keyboard_.poll();
    mouse_.poll();
  }

  // Host +5 V sensing: devices behave as if they were just powered up.
  void hostPowerOn(uint32_t batDelayMs) {
    keyboard_.hostPowerOn(batDelayMs);
    mouse_.hostPowerOn(batDelayMs);
  }
  void hostPowerOff() {
    keyboard_.hostPowerOff();
    mouse_.hostPowerOff();
  }

  bool idle() const { return keyboard_.idle() && mouse_.idle(); }

  Ps2Keyboard& keyboard() { return keyboard_; }
  Ps2Mouse& mouse() { return mouse_; }

 private:
  Ps2Keyboard keyboard_;
  Ps2Mouse mouse_;
};

// --- ASCII -> Set 2 mapping (US layout) -------------------------------------
struct AsciiKey {
  Key key;
  bool shift;
};

// Returns true and fills `out` if `c` is a typeable ASCII character
// (printable range plus \n, \r, \t, \b). The caller presses/releases shift
// around it as needed. Non-ASCII bytes are skipped (returns false).
inline bool asciiToKey(char c, AsciiKey& out) {
  switch (c) {
    case '\b': out = {Key::BACKSPACE, false}; return true;
    case '\t': out = {Key::TAB, false}; return true;
    case '\n': case '\r': out = {Key::RETURN, false}; return true;
    case ' ': out = {Key::SPACE, false}; return true;
    case '!': out = {Key::N1, true}; return true;
    case '"': out = {Key::QUOTE, true}; return true;
    case '#': out = {Key::N3, true}; return true;
    case '$': out = {Key::N4, true}; return true;
    case '%': out = {Key::N5, true}; return true;
    case '&': out = {Key::N7, true}; return true;
    case '\'': out = {Key::QUOTE, false}; return true;
    case '(': out = {Key::N9, true}; return true;
    case ')': out = {Key::N0, true}; return true;
    case '*': out = {Key::N8, true}; return true;
    case '+': out = {Key::EQUALS, true}; return true;
    case ',': out = {Key::COMMA, false}; return true;
    case '-': out = {Key::MINUS, false}; return true;
    case '.': out = {Key::PERIOD, false}; return true;
    case '/': out = {Key::SLASH, false}; return true;
    case '0': out = {Key::N0, false}; return true;
    case '1': out = {Key::N1, false}; return true;
    case '2': out = {Key::N2, false}; return true;
    case '3': out = {Key::N3, false}; return true;
    case '4': out = {Key::N4, false}; return true;
    case '5': out = {Key::N5, false}; return true;
    case '6': out = {Key::N6, false}; return true;
    case '7': out = {Key::N7, false}; return true;
    case '8': out = {Key::N8, false}; return true;
    case '9': out = {Key::N9, false}; return true;
    case ':': out = {Key::SEMICOLON, true}; return true;
    case ';': out = {Key::SEMICOLON, false}; return true;
    case '<': out = {Key::COMMA, true}; return true;
    case '=': out = {Key::EQUALS, false}; return true;
    case '>': out = {Key::PERIOD, true}; return true;
    case '?': out = {Key::SLASH, true}; return true;
    case '@': out = {Key::N2, true}; return true;
    case '[': out = {Key::LEFTBRACKET, false}; return true;
    case '\\': out = {Key::BACKSLASH, false}; return true;
    case ']': out = {Key::RIGHTBRACKET, false}; return true;
    case '^': out = {Key::N6, true}; return true;
    case '_': out = {Key::MINUS, true}; return true;
    case '`': out = {Key::BACKQUOTE, false}; return true;
    case 'a': out = {Key::A, false}; return true;
    case 'b': out = {Key::B, false}; return true;
    case 'c': out = {Key::C, false}; return true;
    case 'd': out = {Key::D, false}; return true;
    case 'e': out = {Key::E, false}; return true;
    case 'f': out = {Key::F, false}; return true;
    case 'g': out = {Key::G, false}; return true;
    case 'h': out = {Key::H, false}; return true;
    case 'i': out = {Key::I, false}; return true;
    case 'j': out = {Key::J, false}; return true;
    case 'k': out = {Key::K, false}; return true;
    case 'l': out = {Key::L, false}; return true;
    case 'm': out = {Key::M, false}; return true;
    case 'n': out = {Key::N, false}; return true;
    case 'o': out = {Key::O, false}; return true;
    case 'p': out = {Key::P, false}; return true;
    case 'q': out = {Key::Q, false}; return true;
    case 'r': out = {Key::R, false}; return true;
    case 's': out = {Key::S, false}; return true;
    case 't': out = {Key::T, false}; return true;
    case 'u': out = {Key::U, false}; return true;
    case 'v': out = {Key::V, false}; return true;
    case 'w': out = {Key::W, false}; return true;
    case 'x': out = {Key::X, false}; return true;
    case 'y': out = {Key::Y, false}; return true;
    case 'z': out = {Key::Z, false}; return true;
    case 'A': out = {Key::A, true}; return true;
    case 'B': out = {Key::B, true}; return true;
    case 'C': out = {Key::C, true}; return true;
    case 'D': out = {Key::D, true}; return true;
    case 'E': out = {Key::E, true}; return true;
    case 'F': out = {Key::F, true}; return true;
    case 'G': out = {Key::G, true}; return true;
    case 'H': out = {Key::H, true}; return true;
    case 'I': out = {Key::I, true}; return true;
    case 'J': out = {Key::J, true}; return true;
    case 'K': out = {Key::K, true}; return true;
    case 'L': out = {Key::L, true}; return true;
    case 'M': out = {Key::M, true}; return true;
    case 'N': out = {Key::N, true}; return true;
    case 'O': out = {Key::O, true}; return true;
    case 'P': out = {Key::P, true}; return true;
    case 'Q': out = {Key::Q, true}; return true;
    case 'R': out = {Key::R, true}; return true;
    case 'S': out = {Key::S, true}; return true;
    case 'T': out = {Key::T, true}; return true;
    case 'U': out = {Key::U, true}; return true;
    case 'V': out = {Key::V, true}; return true;
    case 'W': out = {Key::W, true}; return true;
    case 'X': out = {Key::X, true}; return true;
    case 'Y': out = {Key::Y, true}; return true;
    case 'Z': out = {Key::Z, true}; return true;
    case '{': out = {Key::LEFTBRACKET, true}; return true;
    case '|': out = {Key::BACKSLASH, true}; return true;
    case '}': out = {Key::RIGHTBRACKET, true}; return true;
    case '~': out = {Key::BACKQUOTE, true}; return true;
    case 0x7f: out = {Key::BACKSPACE, false}; return true;
    default: return false;
  }
}

}  // namespace ps2
