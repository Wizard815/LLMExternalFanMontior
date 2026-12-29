// mi50-duo: ESP32 driver for two MI50 fans in one duct, run by fan-bridge.
//
//   fan 1  4-wire PWM fan, the main cooler. PWM straight from D18 through 1k.
//   fan 2  2-wire fan on a relay's NC contact (relay off = fan ON). The backup.
//          (fan-bridge's iLO assist is the tier after it.)
//
// Speaks the USB half of the jbod_fans protocol (gpufans.py), 115200 baud:
//   SET pct=45 pcts=45,0,0 ttl=15 fs=100 t=81.2 fans=1
//       min=25 f2=auto f2on=82 f2max=78 f2off=72 f2sec=120 hot=95   (all one line)
//   STATUS
//   TEST fan2=0 pct=40 sec=20      hand test: either key may be left out; TEST off ends it
// Every reply is one line of JSON.
//
// The server changes the settings, no reflash needed. Each SET carries them;
// a key left out takes its default:
//   min    lowest speed for fan 1, 0-100 (25). A 4-wire fan may still turn at 0.
//   f2     fan 2: auto | on | off (auto)
//   f2on   fan 2 on at this card temperature, 50-90 C (82)
//   f2max  or at this temperature with fan 1 already flat out, up to f2on (78)
//   f2off  off again after f2sec under this, below f2max (72)
//   f2sec  10-900 s (120)
//   hot    everything full from here, above f2on, up to 100 C (95)
//
// Everything fails loud: after boot, after `ttl` seconds without a SET, on a
// stalled fan 1 or at `hot`, fan 1 runs full (or `fs`) and fan 2 is on.
// f2=off and TEST never hold fan 2 off on a stall or at f2on and above.
// TEST runs at most 60 s.

#include <Arduino.h>

#define FW_VERSION "mi50-duo-2.0"

static const int PWM_PIN = 18;     // to fan 1's PWM wire through 1k
static const int TACH_PIN = 19;    // fan 1 tach, pull-up to 3.3 V
static const int RELAY_PIN = 32;   // relay S
static const uint8_t RELAY_ON = HIGH;    // energized = fan 2 OFF
static const bool PWM_INVERTED = false;   // true with an NPN transistor between D18 and the wire

static const int FAN1_MAXED_PCT = 95;
static const int STALL_RPM = 300;
static const int STALL_CHECK_PCT = 20;   // below this a slow or stopped fan is not a stall
static const uint32_t STALL_AFTER_MS = 5000;

struct Settings {
  int minPct = 25;
  int fan2Mode = 0;                        // 0 auto, 1 on, -1 off
  float fan2OnC = 82, fan2MaxedC = 78, fan2OffC = 72, hotC = 95;
  uint32_t fan2OffAfterMs = 120000;
};
static Settings cfg;

static volatile uint32_t pulses = 0, lastPulseUs = 0;
static int cmdPct = -1, failsafePct = 100, pct = 100, rpm = 0;
static uint32_t cmdAtMs = 0, ttlMs = 15000, rpmAtMs = 0, lowSinceMs = 0, coolSinceMs = 0;
static float tempC = -1;
static bool fan2 = true, stalled = false, cooling = false, low = false;
static const char *mode = "failsafe";
static bool auto2 = true;                 // fan 2 as the temperatures ask
static int testPct = -1, testFan2 = -1;   // -1: not overridden
static uint32_t testAtMs = 0, testMs = 0;

static void IRAM_ATTR onTach() {
  uint32_t now = micros();
  if (now - lastPulseUs > 2000) { pulses++; lastPulseUs = now; }   // drops PWM noise
}

static void apply() {
  uint32_t duty = (uint32_t)(PWM_INVERTED ? 100 - pct : pct) * 1023 / 100;
  ledcWrite(PWM_PIN, duty);
  digitalWrite(RELAY_PIN, fan2 ? !RELAY_ON : RELAY_ON);
}

static void control() {
  uint32_t now = millis();
  bool fresh = cmdPct >= 0 && now - cmdAtMs < ttlMs;
  bool hot = fresh && tempC >= cfg.hotC;
  int want = fresh ? constrain(cmdPct, cfg.minPct, 100) : failsafePct;
  if (stalled || hot) want = 100;
  pct = want;
  mode = stalled ? "stall: full" : hot ? "hot: full" : fresh ? "server" : "failsafe";

  // No temperature in a SET (tempC < 0): the server cannot see the cards, so both run.
  bool maxed = pct >= FAN1_MAXED_PCT && tempC >= cfg.fan2MaxedC;
  if (!fresh || stalled || hot || tempC < 0 || maxed || tempC >= cfg.fan2OnC) {
    auto2 = true;
    cooling = false;
  } else if (tempC < cfg.fan2OffC) {
    if (!cooling) { cooling = true; coolSinceMs = now; }
    if (now - coolSinceMs >= cfg.fan2OffAfterMs) auto2 = false;
  } else {
    cooling = false;               // in between: leave fan 2 as it is
  }
  fan2 = auto2;
  // Full speed for any reason the server can't overrule fan 2.
  bool need2 = !fresh || stalled || hot || tempC < 0 || tempC >= cfg.fan2OnC;
  if (cfg.fan2Mode == 1) fan2 = true;
  if (cfg.fan2Mode == -1 && !need2) fan2 = false;
  if (testMs && now - testAtMs >= testMs) testMs = 0;
  if (testMs && !stalled && !(fresh && tempC >= cfg.fan2OnC)) {
    if (testPct >= 0) pct = testPct;
    if (testFan2 >= 0) fan2 = testFan2;
    mode = "test";
  }
  apply();
}

static void measure() {
  uint32_t now = millis();
  if (now - rpmAtMs < 1000) return;
  noInterrupts();
  uint32_t n = pulses;
  pulses = 0;
  interrupts();
  rpm = (int)((uint64_t)n * 30000 / (now - rpmAtMs));   // 2 pulses per turn
  rpmAtMs = now;
  if (rpm < STALL_RPM && pct >= STALL_CHECK_PCT) {
    if (!low) { low = true; lowSinceMs = now; }
    stalled = now - lowSinceMs >= STALL_AFTER_MS;
  } else {
    low = false;
    stalled = false;
  }
}

static void status() {
  Serial.printf("{\"fw\":\"" FW_VERSION "\",\"mode\":\"%s\",\"pct\":%d,\"pcts\":[%d,0,0],"
                "\"rpm\":[%d,0,0],\"stalled\":[%s,false,false],\"wired\":[true,false,false],"
                "\"fan2\":%s,\"min\":%d,\"fan2_mode\":\"%s\",\"fan2_on_c\":%.0f,\"hot_c\":%.0f,"
                "\"server_temp_c\":",
                mode, pct, pct, rpm, stalled ? "true" : "false", fan2 ? "true" : "false", cfg.minPct,
                cfg.fan2Mode == 1 ? "on" : cfg.fan2Mode == -1 ? "off" : "auto", cfg.fan2OnC, cfg.hotC);
  if (tempC < 0) Serial.print("null");
  else Serial.printf("%.1f", tempC);
  Serial.println(",\"link\":\"usb\"}");
}

// The value of " key=" in the line, or NULL.
static const char *value(const char *line, const char *key) {
  size_t n = strlen(key);
  for (const char *p = strchr(line, ' '); p; p = strchr(p + 1, ' '))
    if (!strncmp(p + 1, key, n) && p[1 + n] == '=') return p + 2 + n;
  return NULL;
}

static float number(const char *line, const char *key, float lo, float hi, float dflt) {
  const char *v = value(line, key);
  return v && ((*v >= '0' && *v <= '9')) ? constrain((float)atof(v), lo, hi) : dflt;
}

static void settingsFrom(const char *line) {
  Settings d, s;
  s.minPct = (int)number(line, "min", 0, 100, d.minPct);
  const char *m = value(line, "f2");
  s.fan2Mode = !m ? 0 : !strncmp(m, "on", 2) ? 1 : !strncmp(m, "off", 3) ? -1 : 0;
  s.fan2OnC = number(line, "f2on", 50, 90, d.fan2OnC);
  s.fan2MaxedC = number(line, "f2max", 45, s.fan2OnC, min(d.fan2MaxedC, s.fan2OnC));
  s.fan2OffC = number(line, "f2off", 40, s.fan2MaxedC - 1, min(d.fan2OffC, s.fan2MaxedC - 1));
  s.fan2OffAfterMs = (uint32_t)number(line, "f2sec", 10, 900, 120) * 1000;
  s.hotC = number(line, "hot", s.fan2OnC + 1, 100, max(d.hotC, s.fan2OnC + 1));
  cfg = s;
}

static void testLine(const char *line) {
  const char *v;
  testPct = (v = value(line, "pct")) ? constrain(atoi(v), 0, 100) : -1;   // 0: try to stop fan 1
  testFan2 = (v = value(line, "fan2")) ? atoi(v) != 0 : -1;
  testAtMs = millis();
  testMs = strcmp(line, "TEST off") ? (uint32_t)constrain((v = value(line, "sec")) ? atoi(v) : 20, 1, 60) * 1000 : 0;
  control();
  status();
}

static void serialLine(const char *line) {
  if (!strcmp(line, "STATUS")) { status(); return; }
  if (!strncmp(line, "TEST ", 5)) { testLine(line); return; }
  if (strncmp(line, "SET ", 4)) { Serial.println("{\"error\":\"unknown command\"}"); return; }
  const char *p = value(line, "pcts");                 // fan 1's own speed wins
  if (!p || *p == '-') p = value(line, "pct");
  if (!p || *p < '0' || *p > '9') { Serial.println("{\"error\":\"no pct\"}"); return; }
  cmdPct = constrain(atoi(p), 0, 100);
  cmdAtMs = millis();
  settingsFrom(line);
  const char *v;
  if ((v = value(line, "ttl"))) ttlMs = (uint32_t)constrain(atoi(v), 5, 600) * 1000;
  if ((v = value(line, "fs"))) failsafePct = constrain(atoi(v), 30, 100);
  tempC = (v = value(line, "t")) ? atof(v) : -1;
  control();
  status();
}

static void readSerial() {
  static char line[256];
  static size_t len = 0;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      line[len] = 0;
      if (len) serialLine(line);
      len = 0;
    } else if (len < sizeof(line) - 1) {
      line[len++] = c;
    }
  }
}

void setup() {
  pinMode(RELAY_PIN, OUTPUT);
  digitalWrite(RELAY_PIN, !RELAY_ON);          // fan 2 on before anything else
  ledcAttach(PWM_PIN, 25000, 10);
  apply();
  pinMode(TACH_PIN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(TACH_PIN), onTach, FALLING);
  Serial.begin(115200);
  rpmAtMs = millis();
  enableLoopWDT();                              // a hung loop reboots into full speed
}

void loop() {
  readSerial();
  measure();
  control();
  delay(10);
}
