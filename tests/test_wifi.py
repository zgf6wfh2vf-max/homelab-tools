from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

from homelab_tools.common.config import ConfigError
from homelab_tools.wifi.watch import Detector, Freeze, Settings, State, display, judge, parse_line

T0 = datetime(2026, 12, 1, 9, 35).timestamp()
HOSTS = ("plug-a", "plug-b", "plug-c")


def feed(detector: Detector, silent: dict[str, tuple[float, float]], seconds: int) -> list[Freeze]:
    """Ping every host once a second; ``silent`` maps a host to (from, to) seconds with no answer."""
    freezes = []
    for s in range(seconds):
        for host in HOSTS:
            gap = silent.get(host)
            detector.record(host, T0 + s, not (gap and gap[0] <= s < gap[1]))
        if (f := detector.check(T0 + s + 0.5)) is not None:
            freezes.append(f)
    return freezes


def test_parse_line() -> None:
    assert parse_line("[1764581700.5] 64 bytes from 10.0.0.2: icmp_seq=3 ttl=64 time=6.1 ms") == (
        1764581700.5,
        True,
    )
    assert parse_line("[1764581701.5] no answer yet for icmp_seq=4") == (1764581700.5, False)
    assert parse_line("[1764581701.5] From 10.0.0.1 icmp_seq=4 Destination Host Unreachable") == (
        1764581700.5,
        False,
    )
    late = "[1764581710.0] 64 bytes from 10.0.0.2: icmp_seq=5 ttl=64 time=6502 ms"
    assert parse_line(late) is None  # held up in the freeze: not an answer now
    assert parse_line("PING 10.0.0.2 (10.0.0.2) 56(84) bytes of data.") is None


def test_devices_silent_together_are_a_freeze() -> None:
    detector = Detector(HOSTS, need=2, min_s=5, max_s=60)
    freezes = feed(detector, {"plug-a": (10, 22), "plug-b": (10, 23), "plug-c": (11, 22)}, 50)
    assert len(freezes) == 1
    assert freezes[0].hosts == 3
    assert freezes[0].start == T0 + 10
    assert 11 <= freezes[0].seconds <= 14


def test_a_freeze_soon_after_another_is_merged_but_a_later_one_is_not() -> None:
    detector = Detector(HOSTS, need=2, min_s=5, max_s=60)
    gaps: dict[str, list[tuple[int, int]]] = {
        "plug-a": [(10, 22), (28, 36), (100, 112)],
        "plug-b": [(10, 22), (28, 36), (100, 112)],
    }
    freezes = []
    for s in range(150):
        for host in HOSTS:
            off = any(a <= s < b for a, b in gaps.get(host, []))
            detector.record(host, T0 + s, not off)
        if (f := detector.check(T0 + s + 0.5)) is not None:
            freezes.append(f)
    assert len(freezes) == 2
    assert freezes[0].start == T0 + 10
    assert 25 <= freezes[0].seconds <= 28
    assert freezes[1].start == T0 + 100


def test_one_device_alone_is_not_a_freeze() -> None:
    detector = Detector(HOSTS, need=2, min_s=5, max_s=60)
    assert feed(detector, {"plug-a": (10, 30)}, 40) == []


def test_short_blips_and_long_outages_are_not_counted() -> None:
    detector = Detector(HOSTS, need=2, min_s=5, max_s=60)
    assert feed(detector, {"plug-a": (10, 13), "plug-b": (10, 13)}, 30) == []
    detector = Detector(HOSTS, need=2, min_s=5, max_s=60)
    assert feed(detector, {h: (10, 200) for h in HOSTS}, 220) == []


def test_a_device_switched_off_does_not_mask_or_cause_freezes() -> None:
    detector = Detector(HOSTS, need=2, min_s=5, max_s=60)
    # plug-c is off for the whole run; plug-a and plug-b freeze together once
    freezes = feed(detector, {"plug-c": (0, 400), "plug-a": (300, 312), "plug-b": (300, 312)}, 340)
    assert [f.hosts for f in freezes] == [2]


def test_state_counts_per_day_and_keeps_the_latest(tmp_path: Path) -> None:
    state = State()
    state.add(Freeze(T0, T0 + 12, 3))
    state.add(Freeze(T0 + 300, T0 + 311, 3))
    assert state.days == {"2026-12-01": 2}
    assert state.seconds == {"2026-12-01": 23.0}
    assert state.last == [T0 + 300, 11.0, 3]
    state.save(tmp_path / "s.json")
    assert State.load(tmp_path / "s.json") == state


def test_first_verdict_is_silent_then_changes_alert() -> None:
    state = State(days={"2026-11-29": 0, "2026-11-30": 280}, since="2026-11-29")
    assert judge(state, date(2026, 11, 29), bad=24, ok=2) is None  # first day was only partly watched
    assert state.freezing is None
    assert judge(state, date(2026, 11, 30), bad=24, ok=2) is None
    assert state.freezing is True
    assert judge(state, date(2026, 11, 30), bad=24, ok=2) is None  # already judged
    state.days["2026-12-01"] = 0
    alert = judge(state, date(2026, 12, 1), bad=24, ok=2)
    assert alert is not None
    assert alert[0] == "Wi-Fi freezes have stopped"
    assert "No Wi-Fi freezes on Tue 1 Dec" in alert[1]
    state.days["2026-12-02"] = 10  # in between: no change
    assert judge(state, date(2026, 12, 2), bad=24, ok=2) is None
    assert state.freezing is False
    state.days["2026-12-03"] = 50
    back = judge(state, date(2026, 12, 3), bad=24, ok=2)
    assert back is not None
    assert back[0] == "Wi-Fi freezes are back"


def test_display() -> None:
    state = State(days={"2026-12-01": 4, "2026-11-30": 280}, last=[T0, 12.0, 3], freezing=True)
    assert display(state, 3, 3, date(2026, 12, 1)) == {
        "freezes_today": "4",
        "freezes_yesterday": "280",
        "last_freeze": "Tue 09:35 (12 s)",
        "verdict": "freezing",
        "devices": "3 of 3 answering",
    }
    assert display(State(), 1, 3, date(2026, 12, 1))["verdict"] == "learning"


def test_settings_need_two_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WIFI_HOSTS", "10.0.0.2")
    with pytest.raises(ConfigError):
        Settings.from_env()
    monkeypatch.setenv("WIFI_HOSTS", "10.0.0.2 10.0.0.3; rm")
    with pytest.raises(ConfigError):
        Settings.from_env()
    monkeypatch.setenv("WIFI_HOSTS", "10.0.0.2 10.0.0.3 10.0.0.4")
    assert Settings.from_env().need == 2
