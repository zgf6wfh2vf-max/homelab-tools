"""``wifi-watch``: catch Wi-Fi freezes that stall every device on a band at once.

Runs continuously. It pings a few always-on Wi-Fi devices (smart plugs are ideal) once a second
with the system ``ping``. When at least ``WIFI_NEED`` of them stop answering at the same moment for
``WIFI_MIN_S`` seconds or more, that's a *freeze*: the access point's radio stopped passing traffic,
because no single device's fault would silence the others. A device that is merely switched off
doesn't count, because it doesn't come back within ``WIFI_MAX_S``; gaps longer than that (a router
restart, a power cut) are logged but not counted.

Why: a router whose 2.4 GHz radio pauses for 10-15 s every few minutes breaks video calls and
stalls printing, while the internet itself, wired devices and 5 GHz look fine. Counting freezes
gives evidence for the provider, and an alert when a fix lands.

Each day's count is kept. After a day with ``WIFI_BAD_DAY`` freezes or more, the band is
*freezing*; after a day with ``WIFI_OK_DAY`` or fewer, it's *clear*. Each change between the two
sends one alert (the first day only sets the starting point).

Settings (environment): see ``docs/wifi-watch.md``.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import subprocess
import threading
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from homelab_tools.common.config import ConfigError, Outputs, env_float, env_int, env_str
from homelab_tools.common.metrics import Sample, VictoriaMetrics
from homelab_tools.common.notify import Notifier
from homelab_tools.common.status import write_status

log = logging.getLogger("wifi-watch")

KEEP_DAYS = 60
PUBLISH_S = 60.0
HOST_RE = re.compile(r"[\w.:-]{1,253}")
LINE_RE = re.compile(r"^\[(\d+(?:\.\d+)?)\]\s+(.*)$")
TIME_RE = re.compile(r"time=([\d.]+) ms")
MERGE_S = 20.0  # a freeze starting this soon after the last one ended is the same freeze
LATE_MS = 2000.0  # a reply slower than this was held up in a freeze: it says nothing about now

Alert = tuple[str, str, str]  # title, message, priority


def parse_line(line: str) -> tuple[float, bool] | None:
    """A ``ping -D -O`` line as ``(time, answered)``; ``None`` for anything else.

    ``-O`` prints "no answer yet" about a second after each unanswered request, so a miss is
    stamped one second earlier, when the request was sent. A reply that took longer than
    ``LATE_MS`` was held up during a freeze and released with the rest at the end; it doesn't
    mean the device is answering now, so it's ignored.
    """
    match = LINE_RE.match(line.strip())
    if not match:
        return None
    stamp, text = float(match.group(1)), match.group(2)
    if (rtt := TIME_RE.search(text)) is not None:
        return (stamp, True) if float(rtt.group(1)) < LATE_MS else None
    if "no answer yet" in text or "Unreachable" in text:
        return stamp - 1.0, False
    return None


@dataclass(frozen=True)
class Freeze:
    """A moment when ``hosts`` devices stopped answering together, from ``start`` to ``end``."""

    start: float
    end: float
    hosts: int

    @property
    def seconds(self) -> float:
        """How long it lasted."""
        return self.end - self.start


class Detector:
    """Turns ping answers into freezes.

    Args:
        hosts: The devices being pinged.
        need: How many must be silent together.
        min_s: How long they must be silent to count.
        max_s: Silences longer than this are outages or devices switched off, not freezes.
        merge_s: A freeze that starts within this many seconds of the last one ending is the same
            freeze (devices catch up unevenly as it ends), so a finished freeze is only reported
            once this long has passed without another.
    """

    def __init__(
        self, hosts: Sequence[str], need: int, min_s: float, max_s: float, merge_s: float = MERGE_S
    ) -> None:
        """Start with every device answering."""
        self.need, self.min_s, self.max_s, self.merge_s = need, min_s, max_s, merge_s
        self.silent_since: dict[str, float | None] = dict.fromkeys(hosts)
        self.current: tuple[float, set[str]] | None = None
        self.ended: tuple[float, float, set[str]] | None = None

    def record(self, host: str, stamp: float, answered: bool) -> None:
        """Note one answer or miss from ``host``."""
        if answered:
            self.silent_since[host] = None
        elif self.silent_since.get(host) is None:
            self.silent_since[host] = stamp

    def answering(self) -> int:
        """Devices answering right now."""
        return sum(since is None for since in self.silent_since.values())

    def check(self, now: float) -> Freeze | None:
        """A freeze that has ended, if any."""
        if self.current is None:
            silent = {
                h: s
                for h, s in self.silent_since.items()
                if s is not None and self.min_s <= now - s <= self.max_s
            }
            if len(silent) >= self.need:
                start, hosts = min(silent.values()), set(silent)
                if self.ended is not None and start - self.ended[1] < self.merge_s:
                    start, hosts = self.ended[0], hosts | self.ended[2]
                self.ended = None
                self.current = (start, hosts)
                return None
            if self.ended is not None and now - self.ended[1] >= self.merge_s:
                start, end, hosts = self.ended
                self.ended = None
                return self._report(Freeze(start, end, len(hosts)))
            return None
        start, hosts = self.current
        hosts |= {h for h, s in self.silent_since.items() if s is not None and s >= start - 1}
        if sum(self.silent_since[h] is not None for h in hosts) < self.need:
            self.current = None
            self.ended = (start, now, hosts)
        return None

    def _report(self, freeze: Freeze) -> Freeze | None:
        if freeze.seconds > self.max_s:
            log.info("%d devices silent for %.0f s: an outage, not counted", freeze.hosts, freeze.seconds)
            return None
        return freeze


@dataclass
class State:
    """Kept between runs.

    Attributes:
        days: Freezes per day (ISO date -> count).
        seconds: Total frozen seconds per day.
        last: The latest freeze, as ``[start, seconds, hosts]``.
        freezing: The verdict after the last finished day (``None`` before the first one).
        judged: The last day a verdict was made for.
        since: The first day watched. Only later days, watched from start to finish, are judged.
    """

    days: dict[str, int] = field(default_factory=dict)
    seconds: dict[str, float] = field(default_factory=dict)
    last: list[float] = field(default_factory=list)
    freezing: bool | None = None
    judged: str = ""
    since: str = ""

    @classmethod
    def load(cls, path: Path) -> State:
        """Read the state file, or start fresh."""
        try:
            return cls(**json.loads(path.read_text()))
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        """Write the state file atomically."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__))
        tmp.replace(path)

    def add(self, freeze: Freeze) -> None:
        """Count a freeze on the day it started."""
        day = datetime.fromtimestamp(freeze.start).date().isoformat()
        self.days[day] = self.days.get(day, 0) + 1
        self.seconds[day] = round(self.seconds.get(day, 0.0) + freeze.seconds, 1)
        self.last = [freeze.start, round(freeze.seconds, 1), freeze.hosts]
        oldest = (datetime.fromtimestamp(freeze.start).date() - timedelta(days=KEEP_DAYS)).isoformat()
        for old in [d for d in self.days if d < oldest]:
            self.days.pop(old)
            self.seconds.pop(old, None)


def usual(state: State, before: date, days: int = 7) -> float:
    """Average freezes a day over the ``days`` days before ``before`` that have counts."""
    counts = [state.days.get((before - timedelta(days=n)).isoformat(), 0) for n in range(1, days + 1)]
    return sum(counts) / len(counts)


def judge(state: State, day: date, bad: int, ok: int) -> Alert | None:
    """Verdict for a finished ``day``; an alert when it changes (not on the first verdict)."""
    key = day.isoformat()
    if state.judged >= key or not state.since or key <= state.since:
        return None
    state.judged = key
    count = state.days.get(key, 0)
    freezing = True if count >= bad else False if count <= ok else state.freezing
    previous, state.freezing = state.freezing, freezing
    if previous is None or freezing is None or freezing == previous:
        return None
    if freezing:
        return (
            "Wi-Fi freezes are back",
            f"{count} Wi-Fi freezes on {day:%a %-d %b}: the devices being watched all stopped "
            f"answering together {count} times ({state.seconds.get(key, 0):.0f} s in all). Wired and "
            "other-band devices aren't affected; this is the access point's radio.",
            "default",
        )
    before = usual(state, day)
    return (
        "Wi-Fi freezes have stopped",
        f"{'No' if count == 0 else count} Wi-Fi freezes on {day:%a %-d %b}, after about "
        f"{before:.0f} a day the week before. The fix (or firmware update) seems to have worked.",
        "default",
    )


def display(state: State, answering: int, hosts: int, today: date) -> dict[str, str]:
    """Status fields for ``wifi.json`` (see ``docs/wifi-watch.md``)."""
    count = state.days.get(today.isoformat(), 0)
    yesterday = state.days.get((today - timedelta(days=1)).isoformat())
    last = "none yet"
    if state.last:
        last = f"{datetime.fromtimestamp(state.last[0]):%a %H:%M} ({state.last[1]:.0f} s)"
    verdict = {True: "freezing", False: "clear", None: "learning"}[state.freezing]
    return {
        "freezes_today": str(count),
        "freezes_yesterday": "-" if yesterday is None else str(yesterday),
        "last_freeze": last,
        "verdict": verdict,
        "devices": f"{answering} of {hosts} answering",
    }


def pinger(host: str, out: queue.Queue[tuple[str, float, bool]]) -> None:
    """Ping ``host`` once a second forever, putting each answer or miss on ``out``."""
    while True:
        with subprocess.Popen(
            ["ping", "-n", "-D", "-O", "-i", "1", "-W", "1", host],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as proc:
            assert proc.stdout is not None
            for line in proc.stdout:
                parsed = parse_line(line)
                if parsed:
                    out.put((host, *parsed))
        log.warning("ping %s stopped (exit %s); restarting", host, proc.returncode)
        time.sleep(5)


@dataclass(frozen=True)
class Settings:
    """``wifi-watch`` settings."""

    hosts: tuple[str, ...]
    need: int
    min_s: float
    max_s: float
    bad_day: int
    ok_day: int
    state_file: Path

    @classmethod
    def from_env(cls) -> Settings:
        """Read from the environment."""
        hosts = tuple(env_str("WIFI_HOSTS").split())
        if len(hosts) < 2 or not all(HOST_RE.fullmatch(h) for h in hosts):
            raise ConfigError("WIFI_HOSTS needs two or more addresses, space-separated")
        need = env_int("WIFI_NEED", min(2, len(hosts)))
        if not 2 <= need <= len(hosts):
            raise ConfigError("WIFI_NEED must be between 2 and the number of WIFI_HOSTS")
        return cls(
            hosts=hosts,
            need=need,
            min_s=env_float("WIFI_MIN_S", 5.0),
            max_s=env_float("WIFI_MAX_S", 60.0),
            bad_day=env_int("WIFI_BAD_DAY", 24),
            ok_day=env_int("WIFI_OK_DAY", 2),
            state_file=Path(env_str("WIFI_STATE_FILE", "/var/lib/wifi-watch/state.json")),
        )


def freeze_samples(freeze: Freeze) -> list[Sample]:
    """``wifi_freeze_s`` and ``wifi_freeze_hosts``, stamped when the freeze began."""
    return [
        Sample(
            "wifi",
            {"freeze_s": round(freeze.seconds, 1), "freeze_hosts": freeze.hosts},
            time=datetime.fromtimestamp(freeze.start),
        )
    ]


def drain(source: queue.Queue[tuple[str, float, bool]], timeout: float) -> Iterable[tuple[str, float, bool]]:
    """Everything waiting on ``source``, waiting up to ``timeout`` for the first item."""
    try:
        yield source.get(timeout=timeout)
        while True:
            yield source.get_nowait()
    except queue.Empty:
        return


def watch(outputs: Outputs, settings: Settings) -> None:
    """Ping and count freezes forever."""
    notifier, vm = Notifier(outputs.ntfy_url), VictoriaMetrics(outputs.vm_url)
    state = State.load(settings.state_file)
    state.since = state.since or datetime.now().date().isoformat()
    detector = Detector(settings.hosts, settings.need, settings.min_s, settings.max_s)
    answers: queue.Queue[tuple[str, float, bool]] = queue.Queue()
    for host in settings.hosts:
        threading.Thread(target=pinger, args=(host, answers), daemon=True, name=f"ping {host}").start()
    log.info(
        "watching %s (freeze: %d silent for %.0f s+)", " ".join(settings.hosts), settings.need, settings.min_s
    )
    published = 0.0
    while True:
        for host, stamp, answered in drain(answers, 1.0):
            detector.record(host, stamp, answered)
        now = time.time()
        freeze = detector.check(now)
        if freeze:
            log.info("freeze: %d devices silent for %.0f s", freeze.hosts, freeze.seconds)
            state.add(freeze)
            vm.write(freeze_samples(freeze))
        today = datetime.fromtimestamp(now).date()
        alert = judge(state, today - timedelta(days=1), settings.bad_day, settings.ok_day)
        if alert:
            title, message, priority = alert
            log.info("%s: %s", title, message)
            notifier.send(title, message, priority=priority, tags="signal_strength")
        if freeze or alert or now - published >= PUBLISH_S:
            published = now
            state.save(settings.state_file)
            vm.write(
                [
                    Sample(
                        "wifi",
                        {
                            "hosts_answering": detector.answering(),
                            "freezes_today": state.days.get(today.isoformat(), 0),
                        },
                    )
                ]
            )
            status = display(state, detector.answering(), len(settings.hosts), today)
            write_status(outputs.status_dir, "wifi", status | {"checked": f"{datetime.now():%H:%M}"})


def main() -> None:
    """Entry point: watch continuously."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    watch(Outputs.from_env(), Settings.from_env())


if __name__ == "__main__":
    main()
