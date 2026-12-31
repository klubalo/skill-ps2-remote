# Second unit: straight on the PC's PS/2 ports, supercapacitor hold-up

A D1 mini wired straight to a PC's two PS/2 ports (keyboard and mouse) - no
PS/2->USB converter - and powered from them. Supercapacitors keep it running
(and on Wi-Fi) through a restart or a short power-off of the PC, so the API is
up when the BIOS screen comes. Pins, firmware and the level shifter are the same as for the first unit
([wiring.md](wiring.md)); the power part differs.

The values below are calculated, not measured. Build it, then do the checks in
[Bring-up](#bring-up) before you connect it to a PC you care about.

## Requirements

- It runs from **either** port alone, or from both at once.
- The two ports' +5 V may differ (two converters, two fuses, two supply
  paths): **no current may flow from one port into the other.** Each port
  feeds the unit through its own diode, so the higher one supplies it and the
  lower one carries nothing.
- Both ports belong to **one PC** (one common GND). Do not connect the two
  plugs to two different computers.
- Plugging in the D1 mini's USB for flashing while it sits on the PC is
  allowed: the diodes keep USB power out of the PS/2 ports too.

## Block diagram

```
 J1 keyboard plug ──+5V_KB──┬──[D1]──┐
   CLK, DATA ──[U2 shifter ch 1-2]────────── D1 (GPIO5), D2 (GPIO4)
                            │        │
 J2 mouse plug ───+5V_MS──┬─┼──[D2]──┼──── +5V_SYS ─── 5V pin of the D1 mini
   CLK, DATA ──[U2 shifter ch 3-4]────────── D6 (GPIO12), D5 (GPIO14)
                                                (U2: HV = +5V_SYS, LV = 3V3)
                          │ │        │
                          └─┴[D4]─R5─┼──── A0  (host power sense: either port)
                                     │
                                     └──[R1||R2]──┬── SC+ (supercapacitors)
                                     └──[D3]──────┘   (D3: back to +5V_SYS)

 3V3 of the D1 mini ── U4 reset supervisor ── RST
```

## Schematic

### 1. Power input: one diode per port

```
 J1 pin 4 (+5V_KB) ───────►|──────┬────────────── +5V_SYS ── D1 mini "5V" pin
                          D1      │
                                  │
 J2 pin 4 (+5V_MS) ───────►|──────┤
                          D2      │
                                  ├──── C1 100 µF / 10 V (electrolytic, + at +5V_SYS) ── GND
                                  └──── C2 100 nF ceramic ───────────────────────────── GND

 J1 pin 3, J2 pin 3 (GND) ─────────────── GND (D1 mini, shifters, capacitors, everything)
 J1/J2 pins 2 and 6: not connected
```

- D1, D2: Schottky, at least 1 A, e.g. **SS14** (SMD) or **1N5819** (through
  hole). Forward drop about 0.3 V at 80 mA, 0.45 V at 300 mA; +5V_SYS sits at
  about 4.6-4.7 V, plenty for the 3.3 V regulator on the D1 mini.
- The port with the higher voltage supplies everything; the other diode is
  reverse-biased. What flows backwards is the diode's leakage (SS14: a few µA
  at 5 V and room temperature).
- Option without the drop: an ideal-diode IC per port (e.g. TI LM66100,
  SOT-23-6) instead of D1/D2 - same function, ~0.03 V drop, but SMD.

### 2. Supercapacitor hold-up

```
 +5V_SYS ──┬──[R1 220 Ω]──┬──────────────────┬───────────── SC+
           └──[R2 220 Ω]──┘                  │
                                             │
 +5V_SYS ──────────────|◄─────────────────── ┘   D3: anode at SC+, cathode at +5V_SYS
                       D3

 SC+ ──┬────────────┬──────────────┐
       │            │              │
     C3 5F 2.7V   R3 4.7k     U5 TL431: K and REF at the top, A at the bottom
       │ (−)        │              │
 MID ──┼────────────┼──────────────┤
       │            │              │
     C4 5F 2.7V   R4 4.7k     U6 TL431: K and REF at the top, A at the bottom
       │ (−)        │              │
 GND ──┴────────────┴──────────────┘
```

- **R1 || R2** (2× 220 Ω / 0.25 W in parallel = 110 Ω): limits the charging
  current to about 43 mA, 0.1 W per resistor at the start (empty capacitors),
  so even a shorted cell does not overheat them. 90 % charge after about
  10 min (2 cells) or 21 min (4 cells, below).
- **D3** (SS14 / 1N5819): when +5V_SYS falls (the PC switched off), the
  capacitors feed the D1 mini through D3, around the 110 Ω.
- **C3, C4**: Tecate PowerBurst 5 F / 2.7 V, in series = 2.5 F / 5.4 V. Mind
  the polarity. The pair charges to +5V_SYS (no diode in the charging path,
  0.05 V across the 110 Ω from the balancing current): 4.6-4.7 V, about
  2.35 V per cell.
- **R3, R4** 4.7 kΩ (any power, 1-5 %): balance the cells' leakage over hours.
  2.2-10 kΩ works; 1 kΩ would waste 2.3 mA through the 110 Ω and cost ~15 % of
  the hold-up.
- **U5, U6 TL431** (TO-92), each with REF tied to K: a 2.5 V clamp across each
  cell. While charging, the voltage splits by capacitance, not by the
  resistors; with the usual capacitance tolerance (check your datasheet; -10 /
  +30 % is common) the smaller cell could reach ~2.9 V when a port gives
  5.25 V. The TL431 stays off below 2.5 V (well under 1 µA) and takes the
  charging current (43 mA x 2.5 V = 0.11 W) once a cell reaches it. Leave them
  out only if you checked both cells stay below 2.6 V on the highest port
  voltage you expect.
- **4 cells (2s2p)**: put C5 parallel to C3 and C6 parallel to C4 (R3/R4 and
  the TL431s stay one per level): 5 F, double hold-up, double charging time.

### 3. Host power sense (A0)

```
 +5V_KB (J1 pin 4) ──►|──┐
                    D4a  │
 +5V_MS (J2 pin 4) ──►|──┴──[R5 220k]─── A0 (D1 mini; its own 220k/100k divider follows)
                    D4b
```

- D4: **BAT54C** (dual Schottky, common cathode, SOT-23) or 2× BAT85 /
  1N4148. It ORs the two ports **before** D1/D2 and the capacitors, so A0 sees
  the PC's power and not the capacitors. No current flows between the ports
  through it.
- Expected reading: ~4.7 V after D4 -> about 890 of 1023 counts (firmware
  thresholds: on >= 600, off <= 400). With both plugs pulled out it reads
  ~0 (nothing else feeds the ports' +5 V).
- Firmware: `#define PS2_HOST_SENSE 1` in `config.h`. The unit then keeps the
  lines released while the PC is off and sends BAT (keyboard `AA`, mouse
  `AA 00`) 0.5 s after the PC's 5 V comes back, as a freshly powered keyboard
  does. Without it the PC would not know the "keyboard" is there after a cold
  start, because the ESP did not restart.

### 4. Level shifter: one 4-channel module on +5V_SYS

One BSS138 4-channel module ("I2C level shifter") for all four lines, as on
the first unit, with its HV side on the combined +5V_SYS (after D1/D2):

```
 U2 HV  = +5V_SYS                      U2 LV  = 3V3 of the D1 mini
 U2 GND = GND
 HV1 = J1 pin 5 (keyboard CLK)  - LV1 = D1 (GPIO5)
 HV2 = J1 pin 1 (keyboard DATA) - LV2 = D2 (GPIO4)
 HV3 = J2 pin 5 (mouse CLK)     - LV3 = D6 (GPIO12)
 HV4 = J2 pin 1 (mouse DATA)    - LV4 = D5 (GPIO14)
```

What it costs, compared with one module per port (HV from each port):

- **Between the ports:** nothing flows. A line whose port gives 5.1 V is pulled
  by the PC's pull-up and the module's 10k towards +5V_SYS (4.6 V): ~30 µA
  from that port into +5V_SYS, which D1/D2 keep out of the other port.
- **PC off, capacitors holding +5V_SYS:** the module's HV pull-ups feed about
  0.3 mA per line into the PC's lines (and through its pull-ups into its 5 V
  rail). Per-port modules do not avoid this: an unpowered port's lines then
  get ~0.27 mA each from the LV pull-ups through the BSS138 body diodes. Either
  way ~1.2 mA for four lines, against ~80 mA for the ESP: no real loss of
  hold-up. Many boards power PS/2 from 5 V standby anyway.
- **A0 sense** stays clean: no shifter feeds the ports' +5 V, so with both
  plugs pulled out A0 reads ~0.
- **Optional:** remove the module's four HV-side 10k pull-ups. The PC (or a
  converter) has its own pull-ups on CLK and DATA, so the shifter still
  works, and nothing flows from +5V_SYS into a switched-off PC; only the LV
  side's ~0.27 mA per line through the body diodes remains. Keep them if the
  unit may be tested on a host without pull-ups.

### 5. Reset supervisor

```
 3V3 (D1 mini) ── U4 VDD
 GND ──────────── U4 VSS
 RST (D1 mini) ── U4 OUT (open drain; the D1 mini has a 10k pull-up on RST)
```

- U4: **MCP111-290** (2.90 V, open drain, TO-92 or SOT-23) or TLV803 with a
  ~2.9 V threshold. The ESP8266 has no reliable brown-out reset: when the
  capacitors run down slowly and the PC comes back, it can hang instead of
  restarting. Open drain, so it does not fight the board's RESET button.

## How long it lasts

From 4.65 V down to the supervisor's reset (3V3 at 2.9 V, +5V_SYS around
3.0-3.5 V), Wi-Fi on without power saving (~80 mA):

| Capacitors | Hold-up (estimate) | Charge to 90 % |
|---|---|---|
| 2 in series (2.5 F) | ~35-40 s | ~10 min |
| 2s2p, 4 cells (5 F) | ~75 s | ~21 min |

Enough for a restart and for a short power-off. A modem-sleep mode in the
firmware while the PC is off (~20 mA) would stretch it about four times; the
firmware does not have it yet.

## Parts

| Ref | Part | Qty |
|---|---|---|
| J1, J2 | PS/2 male plug with cable (6-pin mini-DIN), e.g. from an old keyboard and mouse; AT PCs: DIN-5 adapter | 2 |
| D1, D2, D3 | SS14 or 1N5819 Schottky, 1 A | 3 |
| D4 | BAT54C (or 2× BAT85 / 1N4148) | 1 |
| R1, R2 | 220 Ω 0.25 W | 2 |
| R3, R4 | 4.7 kΩ | 2 |
| R5 | 220 kΩ | 1 |
| C1 | 100 µF / 10 V electrolytic | 1 |
| C2 | 100 nF ceramic | 1 |
| C3, C4 (C5, C6) | Tecate PowerBurst 5 F / 2.7 V | 2 (4) |
| U2 | BSS138 4-channel bidirectional level shifter module | 1 |
| U4 | MCP111-290 (or TLV803, ~2.9 V, open drain) | 1 |
| U5, U6 | TL431 (TO-92) | 2 |
| - | Wemos D1 mini (with the VBUS diode, as the original board) | 1 |

## Bring-up

1. **Without the D1 mini and the capacitors**: power J1 pin 4 from a lab
   supply (5.0 V) and J2 pin 4 from another (4.8 V), GND common. +5V_SYS
   ≈ 4.6-4.7 V; the current out of the 4.8 V supply is only leakage (µA).
   Swap the voltages: the other supply now carries the load.
2. **Capacitors**: fit C3/C4, power one input at the highest voltage you
   expect (5.25 V). Measure both cell voltages during the first charge and
   after an hour: each below 2.6 V, the pair 4.6-4.8 V.
3. **D1 mini, firmware with `PS2_HOST_SENSE 1`**: `GET /status` shows the A0
   reading (`host.adc`, ~890), `host.power_sense: true` and `host.powered: true`.
4. **Hold-up**: switch the supply off, watch `uptime_s` keep counting and the
   time until the supervisor resets the ESP; switch on again before that and
   check the PC (or `doctor`) sees the keyboard and the mouse (BAT sent).
5. Only then plug it into a PC. Watch `probe 20000` while the PC powers up
   (CLK/DATA order, [wiring.md](wiring.md#checking-the-wiring)).
