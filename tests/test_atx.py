import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import atx_fan  # noqa: E402


def fake_chip(fans):
    """A fake nct6687 hwmon dir: fans = {channel: (rpm, pwm, enable, label)}."""
    root = tempfile.mkdtemp()
    d = os.path.join(root, "hwmon", "hwmon10")
    os.makedirs(d)
    w = lambda n, v: open(os.path.join(d, n), "w").write(str(v))
    w("name", "nct6687")
    for ch, (rpm, pwm, en, label) in fans.items():
        w(f"fan{ch}_input", rpm); w(f"fan{ch}_label", label)
        w(f"pwm{ch}", pwm); w(f"pwm{ch}_enable", en)
    w("temp2_input", 43000); w("temp2_label", "System")
    return root, d


def read(d, n):
    return open(os.path.join(d, n)).read().strip()


BOARD = {1: (800, 89, 2, "CPU Fan"), 4: (1170, 153, 2, "System Fan #2"),
         6: (1950, 153, 2, "System Fan #4"), 3: (0, 153, 2, "System Fan #1")}


def test_finds_chip_under_platform_dir():
    root, d = fake_chip(BOARD)
    assert atx_fan.find_hwmon("nct6687", [root]) == d


def test_parse_channels():
    assert atx_fan.parse_channels("4, 6") == [4, 6]
    for bad in ("", "0"):
        try:
            atx_fan.parse_channels(bad)
            assert False, bad
        except ValueError:
            pass


def test_take_over_never_below_board_duty_then_hand_back():
    root, d = fake_chip(BOARD)
    c = atx_fan.AtxFanController(hwmon_dir=d, channels=[4, 6])
    assert c.set_fan_floor_pct(40)                    # 40% = 102 < board's 153
    assert read(d, "pwm4_enable") == "1" and read(d, "pwm4") == "153"
    assert c.set_fan_floor_pct(100)
    assert read(d, "pwm4") == "255" and read(d, "pwm6") == "255"
    assert read(d, "pwm1_enable") == "2"              # CPU fan never touched
    assert c.set_fan_floor_pct(0)
    assert read(d, "pwm4_enable") == "2" and read(d, "pwm6_enable") == "2"


def test_read_status_lists_spinning_and_driven_fans():
    root, d = fake_chip(BOARD)
    c = atx_fan.AtxFanController(hwmon_dir=d, channels=[4, 6])
    st = c.read_status()
    names = [f["name"] for f in st["fans"]]
    assert names == ["CPU Fan", "System Fan #2 *", "System Fan #4 *"]   # fan3 is stopped, not driven
    assert [f["driven"] for f in st["fans"]] == [False, True, True]
    assert st["floor_pct"] == 0 and st["ambient_c"] == 43.0
    c.set_fan_floor_pct(80)
    st = c.read_status()
    assert st["floor_pct"] == 80 and st["fans"][1]["mode"] == "fan-bridge"


def test_unwritable_chip_is_refused():
    root, d = fake_chip(BOARD)
    os.chmod(os.path.join(d, "pwm4"), 0o444)
    if os.access(os.path.join(d, "pwm4"), os.W_OK):   # running as root: chmod doesn't stop us
        return
    try:
        atx_fan.AtxFanController(hwmon_dir=d, channels=[4])
        assert False
    except PermissionError:
        pass


OWNED_BOARD = {**BOARD, 2: (0, 255, 2, "Pump Fan")}   # pump header, no tach


def test_owned_channel_taken_at_start_follows_floor_and_never_handed_back():
    root, d = fake_chip(OWNED_BOARD)
    c = atx_fan.AtxFanController(hwmon_dir=d, channels=[4, 6], owned=[2], owned_min_pct=30)
    assert read(d, "pwm2_enable") == "1" and read(d, "pwm2") == str(atx_fan.pct_to_pwm(30))
    assert read(d, "pwm4_enable") == "2"              # shared channels untouched until needed
    c.set_fan_floor_pct(80)
    assert read(d, "pwm2") == "204" and read(d, "pwm4") == "204"
    c.set_fan_floor_pct(10)                           # below the owned idle minimum
    assert read(d, "pwm2") == str(atx_fan.pct_to_pwm(30))
    c.set_fan_floor_pct(0)
    assert read(d, "pwm2_enable") == "1" and read(d, "pwm4_enable") == "2"
    c.release()                                       # exit: owned fan to 100%
    assert read(d, "pwm2_enable") == "1" and read(d, "pwm2") == "255"


def test_owned_only_needs_no_atx_fans_and_stays_out_of_floor():
    root, d = fake_chip(OWNED_BOARD)
    c = atx_fan.AtxFanController(hwmon_dir=d, channels=[], owned=[2], owned_min_pct=40)
    st = c.read_status()
    pump = [f for f in st["fans"] if f.get("owned")]
    assert len(pump) == 1 and pump[0]["health"] == "no tach" and not pump[0]["driven"]
    assert st["floor_pct"] == 0                       # owned duty is not adopted as a floor


def test_owned_channel_removed_from_shared_list():
    root, d = fake_chip(OWNED_BOARD)
    c = atx_fan.AtxFanController(hwmon_dir=d, channels=[2, 4], owned=[2])
    assert c.channels == [4] and c.owned == [2]


def test_split_floors_gpu_blower_and_system_fans():
    """Assist on: the blower (owned ch3) follows the GPU floor, the case fans
    (shared 4, 6) get the assist floor or go back to the board at 0."""
    root, d = fake_chip(BOARD)
    c = atx_fan.AtxFanController(hwmon_dir=d, channels=[4, 6], owned=[3], owned_min_pct=30)
    assert c.set_floors(100, 0)
    assert read(d, "pwm3") == "255" and read(d, "pwm3_enable") == "1"
    assert read(d, "pwm4_enable") == "2" and read(d, "pwm6_enable") == "2"     # board keeps the case fans
    assert c.set_floors(100, 80)
    assert read(d, "pwm4") == "204" and read(d, "pwm4_enable") == "1"
    assert c.read_status()["owned_pct"] == 100
    assert c.set_floors(0, 0)
    assert read(d, "pwm3") == "76" and read(d, "pwm4_enable") == "2"          # blower idles at 30%, never board
