// mi50-duo: ESP32 driver for two MI50 fans in one duct, run by fan-bridge.
//
//   fan 1  4-wire PWM fan, the main cooler. PWM straight from D18 through 1k.
//   fan 2  2-wire fan on a relay's NC contact (relay off = fan ON). The backup:
//          on at 82 C, or at 78 C with fan 1 already flat out, or when fan 1
//          stalls; off after 2 minutes under 72 C.
//          (fan-bridge's iLO assist is the tier after it, from 84 C.)
//
// Speaks the USB half of the jbod_fans protocol (gpufans.py), 115200 baud:
//   SET pct=45 pcts=45,0,0 ttl=15 fs=100 t=81.2 fans=1
//   STATUS
//   TEST fan2=0 pct=40 sec=20      hand test: either key may be left out; TEST off ends it
// Every reply is one line of JSON.
//
// Everything fails loud: after boot, after `ttl` seconds without a SET, on a
// stalled fan 1 or at 95 C, fan 1 runs full (or `fs`) and fan 2 is on.
// TEST overrides run at most 60 s. A stall ignores them, and so does a card at
// 82 C or more.

#include <Arduino.h>

#define FW_VERSION "mi50-duo-1.2"

static const int PWM_PIN = 18;     // to fan 1's PWM wire through 1k
static const int TACH_PIN = 19;    // fan 1 tach, pull-up to 3.3 V
static const int RELAY_PIN = 32;   // relay S
static const uint8_t RELAY_ON = HIGH;    // energized = fan 2 OFF
static const bool PWM_INVERTED = false;   // true with an NPN transistor between D18 and the wire

static const int MIN_PCT = 25;
static const int FAN1_MAXED_PCT = 95;
static const float FAN2_ON_C = 82, FAN2_MAXED_C = 78, FAN2_OFF_C = 72, HOT_C = 95;
static const uint32_t FAN2_OFF_AFTER_MS = 120000;
static const int STALL_RPM = 300;
static const uint32_t STALL_AFTER_MS = 5000;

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
  bool hot = fresh && tempC >= HOT_C;
  int want = fresh ? constrain(cmdPct, MIN_PCT, 100) : failsafePct;
  if (stalled || hot) want = 100;
  pct = want;
  mode = stalled ? "stall: full" : hot ? "hot: full" : fresh ? "server" : "failsafe";

  // No temperature in a SET (tempC < 0): the server cannot see the cards, so both run.
  bool maxed = pct >= FAN1_MAXED_PCT && tempC >= FAN2_MAXED_C;
  if (!fresh || stalled || hot || tempC < 0 || maxed || tempC >= FAN2_ON_C) {
    auto2 = true;
    cooling = false;
  } else if (tempC < FAN2_OFF_C) {
    if (!cooling) { cooling = true; coolSinceMs = now; }
    if (now - coolSinceMs >= FAN2_OFF_AFTER_MS) auto2 = false;
  } else {
    cooling = false;               // in between: leave fan 2 as it is
  }
  fan2 = auto2;
  if (testMs && now - testAtMs >= testMs) testMs = 0;
  if (testMs && !stalled && !(fresh && tempC >= FAN2_ON_C)) {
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
  bool stopAsked = testMs && testPct == 0;       // a stopped fan is no stall then
  if (rpm < STALL_RPM && !stopAsked) {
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
                "\"fan2\":%s,\"server_temp_c\":",
                mode, pct, pct, rpm, stalled ? "true" : "false", fan2 ? "true" : "false");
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
  const char *v;
  if ((v = value(line, "ttl"))) ttlMs = (uint32_t)constrain(atoi(v), 5, 600) * 1000;
  if ((v = value(line, "fs"))) failsafePct = constrain(atoi(v), 30, 100);
  tempC = (v = value(line, "t")) ? atof(v) : -1;
  control();
  status();
}

static void readSerial() {
  static char line[200];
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
