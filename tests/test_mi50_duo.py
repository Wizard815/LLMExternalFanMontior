"""The mi50-duo sketch, built for the PC against a tiny Arduino stand-in and
driven with the lines gpufans.py really sends."""

import json
import pathlib
import shutil
import subprocess

import pytest

import config  # noqa: F401  (before gpufans: config imports it)
import gpufans

ROOT = pathlib.Path(__file__).resolve().parent.parent

STUB = r"""
#pragma once
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <algorithm>
using std::min;
using std::max;
#define HIGH 1
#define LOW 0
#define OUTPUT 1
#define INPUT_PULLUP 2
#define FALLING 2
#define IRAM_ATTR
#define constrain(x, a, b) ((x) < (a) ? (a) : (x) > (b) ? (b) : (x))
static uint32_t fakeMs = 0;
static int relayLevel = -1, duty = -1;
static void (*isr)() = nullptr;
static uint32_t millis() { return fakeMs; }
static uint32_t micros() { static uint32_t us = 0; us += 5000; return us; }
static void delay(int) {}
static void pinMode(int, int) {}
static void digitalWrite(int, int v) { relayLevel = v; }
static void ledcAttach(int, int, int) {}
static void ledcWrite(int, uint32_t v) { duty = v; }
static int digitalPinToInterrupt(int p) { return p; }
static void attachInterrupt(int, void (*f)(), int) { isr = f; }
static void noInterrupts() {}
static void interrupts() {}
static void enableLoopWDT() {}
struct FakeSerial {
  const char *in = "";
  void begin(int) {}
  int available() { return *in != 0; }
  int read() { return *in++; }
  void print(const char *s) { fputs(s, stdout); }
  void println(const char *s) { puts(s); }
  template <class... A> void printf(const char *f, A... a) { ::printf(f, a...); }
} Serial;
"""

# stdin: "run <seconds> <rpm>" advances time, "pins" prints the outputs, anything else is serial.
MAIN = r"""
#include "sketch.cpp"
int main() {
  setup();
  char buf[256];
  while (fgets(buf, sizeof buf, stdin)) {
    int sec, fan;
    if (sscanf(buf, "run %d %d", &sec, &fan) == 2) {
      for (int s = 0; s < sec; s++) {
        for (int i = 0; i < fan / 30; i++) isr();
        fakeMs += 1000;
        loop();
      }
    } else if (!strncmp(buf, "pins", 4)) {
      printf("{\"relay\":%d,\"duty\":%d}\n", relayLevel, duty);
    } else {
      Serial.in = buf;
      loop();
      Serial.in = "";      // buf is reused for the next line
    }
    fflush(stdout);
  }
}
"""


@pytest.fixture(scope="module")
def board(tmp_path_factory):
    cxx = shutil.which("g++") or shutil.which("clang++")
    if not cxx:
        pytest.skip("no C++ compiler")
    d = tmp_path_factory.mktemp("duo")
    (d / "Arduino.h").write_text(STUB)
    (d / "sketch.cpp").write_text((ROOT / "esp32/mi50_duo/mi50_duo.ino").read_text())
    (d / "main.cpp").write_text(MAIN)
    subprocess.run([cxx, "-std=c++17", "-I", str(d), str(d / "main.cpp"), "-o", str(d / "duo")], check=True)

    def run(*lines):
        out = subprocess.run([str(d / "duo")], input="".join(x + "\n" for x in lines),
                             capture_output=True, text=True, check=True).stdout
        return [json.loads(x) for x in out.splitlines()]

    return run


def send(pct, temp, ttl=600):
    return gpufans.serial_line([pct, 0, 0], ttl, 100, temp, fans="1")


def test_boot_is_full_with_both_fans(board):
    st, pins = board("STATUS", "pins")
    assert st["mode"] == "failsafe" and st["pct"] == 100 and st["fan2"]
    assert pins == {"relay": 0, "duty": 1023}       # relay off, PWM high = full


def test_cool_card_slows_fan1_then_drops_fan2_after_two_minutes(board):
    out = board(send(30, 45), "run 60 2000", "STATUS", "run 61 2000", "STATUS", "pins")
    assert out[0]["pct"] == 30 and out[1]["fan2"] and not out[2]["fan2"]
    assert out[2]["rpm"][0] == pytest.approx(2000, abs=60)
    assert out[3] == {"relay": 1, "duty": 306}      # 30 % of 1023


@pytest.mark.parametrize("pct,temp", [(100, 80), (40, 85), (30, 96)])
def test_load_or_heat_brings_fan2_back(board, pct, temp):
    out = board(send(30, 45), "run 130 2000", send(pct, temp))
    assert out[1]["fan2"]
    if temp >= 95:
        assert out[1]["pct"] == 100 and out[1]["mode"] == "hot: full"


@pytest.mark.parametrize("pct,temp", [(90, 80), (100, 70), (50, 81)])
def test_fan2_stays_off_while_fan1_copes(board, pct, temp):
    out = board(send(30, 45), "run 130 2000", send(pct, temp))
    assert not out[1]["fan2"] and out[1]["pct"] == pct


def test_silence_and_stall_fail_full(board):
    quiet = board(send(30, 45, ttl=15), "run 16 2000", "STATUS")
    assert quiet[1]["mode"] == "failsafe" and quiet[1]["pct"] == 100 and quiet[1]["fan2"]
    stall = board(send(30, 45), "run 130 2000", "run 8 0", "STATUS")
    assert stall[1]["stalled"][0] and stall[1]["pct"] == 100 and stall[1]["fan2"]


def test_bad_lines_are_errors(board):
    for line in ("HELLO", "SET ttl=5", "SET pct=x"):
        assert "error" in board(line)[0]


def test_no_temperature_keeps_fan2_on(board):
    out = board(send(30, 45), "run 130 2000", send(30, 45), "SET pct=60 ttl=15 fs=100")
    assert not out[1]["fan2"] and out[2]["fan2"]


def test_hand_test_switches_fan2_at_once_and_runs_out(board):
    out = board("TEST fan2=0 pct=40 sec=20", "pins", "run 21 2000", "STATUS")
    assert out[0]["mode"] == "test" and out[0]["pct"] == 40 and not out[0]["fan2"]
    assert out[1] == {"relay": 1, "duty": 409}
    assert out[2]["mode"] == "failsafe" and out[2]["pct"] == 100 and out[2]["fan2"]


def test_hand_test_never_beats_a_hot_card_or_a_stall(board):
    out = board(send(50, 85), "TEST fan2=0 pct=30", "TEST off", send(30, 40), "run 6 0", "TEST fan2=0 pct=30")
    assert out[1]["fan2"] and out[1]["pct"] == 50
    assert out[-1]["stalled"][0] and out[-1]["fan2"] and out[-1]["pct"] == 100


def test_hand_test_can_stop_both_fans_without_calling_it_a_stall(board):
    out = board("TEST fan2=0 pct=0 sec=30", "pins", "run 10 0", "STATUS", "run 21 2000", "STATUS")
    assert out[1] == {"relay": 1, "duty": 0}
    assert out[2]["mode"] == "test" and out[2]["pct"] == 0 and not out[2]["stalled"][0]
    assert out[3]["mode"] == "failsafe" and out[3]["pct"] == 100 and out[3]["fan2"]


def with_settings(pct, temp, **change):
    """A SET as fan-bridge sends it, settings and all."""
    s = {**gpufans.DEFAULTS, **change}
    pcts = gpufans.wire_pcts([pct, 0, 0], {**s, "gpu_fans_fitted": "1"})
    return gpufans.serial_line(pcts, 600, 100, temp, fans="1", extra=gpufans.config_args(s))


def test_server_can_send_0_percent_without_calling_it_a_stall(board):
    out = board(with_settings(0, 45, gpu_fans_min_pct=0), "run 20 0", "STATUS", "pins")
    assert out[1]["pct"] == 0 and not out[1]["stalled"][0]
    assert out[2]["duty"] == 0


def test_manual_speed_goes_below_the_auto_minimum(board):
    out = board(with_settings(10, 45, gpu_fans_mode="manual", gpu_fans_manual_pct=10))
    assert out[0]["pct"] == 10 and out[0]["min"] == 10


def test_server_moves_the_fan2_temperatures(board):
    line = dict(gpu_fan2_on_c=60, gpu_fan2_max_c=55, gpu_fan2_off_c=50, gpu_fan2_off_sec=10)
    out = board(with_settings(30, 45, **line), "run 11 2000", "STATUS", with_settings(30, 61, **line))
    assert not out[1]["fan2"] and out[2]["fan2"] and out[2]["fan2_on_c"] == 60


def test_fan2_off_yields_to_heat_silence_and_stall(board):
    off = dict(gpu_fan2_mode="off")
    out = board(with_settings(30, 45, **off), with_settings(30, 83, **off), with_settings(30, 45, **off),
                "run 8 0", "STATUS")
    assert [x["fan2"] for x in out] == [False, True, False, True]
    on = board(with_settings(30, 45, gpu_fan2_mode="on"), "run 130 2000", "STATUS")
    assert on[1]["fan2"]


def test_nonsense_settings_are_clamped(board):
    out = board("SET pct=30 ttl=600 t=45 min=900 f2on=200 hot=5 f2sec=x")
    assert out[0]["min"] == 100 and out[0]["fan2_on_c"] == 90 and out[0]["hot_c"] == 91


def test_longest_settings_line_fits(board):
    line = with_settings(100, 104.5, gpu_fans_mode="manual", gpu_fans_manual_pct=100, gpu_fan2_off_sec=900,
                         gpu_fans_hot_c=100)
    assert len(line) < 200
