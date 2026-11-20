"""``octopus-sessions``: alerts for Octopus Power Down / Power Up sessions and free-electricity events.

Octopus runs demand-flexibility events through its GraphQL API:

* **Saving sessions** (backend API, ``savingSessions``): *Power Down* (``TURN_DOWN``: you are paid
  Octopoints for each kWh you import *below* your usual level for that hour), *Power Up*
  (``TURN_UP``: use more), and *Weekend Happy Hours*. You opt in to each event in the Octopus app or
  from the invitation email.
* **Flexibility campaigns** (``customerFlexibilityCampaignEvents``): e.g. ``free_electricity``
  (national free hours, which ended in 2025) and regional ``power_ups_<network>`` events.

This tool only reads: it sends a notification when a new event is announced (saying whether you
have joined it), and another once Octopus has worked out the result of an event you joined -
including when it paid nothing because of ``MISSING_READINGS``, which is worth raising with Octopus.
It also checks which meter your saving-sessions sign-up is on: Octopus can register it against an
*export* MPAN, which has no import readings, so every Power Down then fails with
``MISSING_READINGS``. That is reported once (high priority), with "OK again" when it is fixed.
It never joins events for you.

Battery check (optional, when ``BATTERY_KWH`` and ``VM_URL`` are set): for a Power Down you have
joined that starts within ``SESSION_BATTERY_HOURS`` (8), it simulates the battery from its current
charge until the session ends, using the same model as ``battery-check`` (typical house use for each
half-hour, the saved solar forecast). If the house would need more than ``SESSION_SHORTFALL_KWH``
(0.2) from the grid during the session, it says so once, with roughly when the battery runs out.

Authentication: your account API key (the same one ``octopus-collector`` uses) is exchanged for a
short-lived token with the ``obtainKrakenToken`` mutation.

Settings (environment): ``OCTOPUS_API_KEY_FILE`` / ``OCTOPUS_API_KEY``, ``OCTOPUS_CONFIG``,
``SESSION_TYPES`` (``TURN_DOWN TURN_UP``), ``CAMPAIGNS`` (``free_electricity``),
``OCTOPOINTS_PER_POUND`` (800), ``SESSIONS_STATE_FILE``, ``NTFY_URL``, ``STATUS_DIR``; for the
battery check ``VM_URL``, ``BATTERY_KWH``, ``SESSION_BATTERY_HOURS``, ``SESSION_SHORTFALL_KWH`` and
``battery-check``'s battery settings (``BATTERY_RESERVE_PCT``, ``SOLAR_CURVE_FILE``, ...).
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from homelab_tools.battery.check import (
    Outlook,
    Settings,
    load_history,
    outlook_between,
    round_to_slot,
    slot_floor,
)
from homelab_tools.common.config import ConfigError, Outputs, env_float, env_str
from homelab_tools.common.metrics import vm_query, vm_range
from homelab_tools.common.notify import Notifier
from homelab_tools.common.status import write_status
from homelab_tools.forecast.solar import load_curve

log = logging.getLogger("octopus-sessions")

MAIN = "https://api.octopus.energy/v1/graphql/"
BACKEND = "https://api.backend.octopus.energy/v1/graphql/"

#: Posts a GraphQL query: (endpoint, query, variables, token or "") -> decoded response.
Post = Callable[[str, str, Mapping[str, Any], str], dict[str, Any]]

TOKEN_MUTATION = "mutation($key: String!) { obtainKrakenToken(input: {APIKey: $key}) { token } }"
SESSIONS_QUERY = """
query($account: String!) {
  savingSessions {
    events { id code startAt endAt status eventType rewardPerKwhInOctoPoints }
    account(accountNumber: $account) {
      hasJoinedCampaign tokenBalance signedUpMeterPoint { mpan }
      joinedEvents { eventId startAt endAt eventType eventStatus resultsStatus rewardGivenInOctoPoints }
    }
  }
}"""
CAMPAIGN_QUERY = """
query($account: String!, $mpan: String!, $slug: String!) {
  customerFlexibilityCampaignEvents(
    accountNumber: $account, supplyPointIdentifier: $mpan, campaignSlug: $slug, first: 10
  ) { edges { node { code startAt endAt } } }
}"""

#: Result statuses that are not final yet; the result is reported once the status moves on.
PENDING_RESULTS = ("CALCULATING", "PENDING", "IN_PROGRESS", "PROCESSING")

NAMES = {"TURN_DOWN": "Power Down", "TURN_UP": "Power Up", "WEEKEND_HAPPY_HOUR": "Weekend Happy Hour"}


class OctopusGraphQLError(RuntimeError):
    """The API returned errors and no usable data."""


def http_post(
    url: str, query: str, variables: Mapping[str, Any], token: str, attempts: int = 3, pause: float = 5.0
) -> dict[str, Any]:
    """Default :data:`Post`: a JSON POST, returning the decoded body (including GraphQL errors).

    A timeout, connection error or server error (HTTP 5xx) is retried, up to ``attempts`` tries
    ``pause`` seconds apart: the API occasionally takes too long to answer.
    """
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = token
    body = json.dumps({"query": query, "variables": dict(variables)}).encode()
    request = urllib.request.Request(url, data=body, headers=headers)
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as resp:
                result: dict[str, Any] = json.load(resp)
                return result
        except urllib.error.HTTPError as exc:
            if exc.code < 500:  # GraphQL validation errors come back as HTTP 400
                errors: dict[str, Any] = json.loads(exc.read() or b"{}")
                return errors
            if attempt == attempts:
                raise
        except OSError:  # timeouts and connection errors
            if attempt == attempts:
                raise
        log.warning("Octopus API request failed (try %d of %d); retrying in %.0f s", attempt, attempts, pause)
        time.sleep(pause)
    raise AssertionError("unreachable")


def data(response: Mapping[str, Any], name: str) -> Any:
    """``response["data"][name]``, raising :class:`OctopusGraphQLError` with the API's message if absent."""
    value = (response.get("data") or {}).get(name)
    if value is None:
        messages = "; ".join(e.get("message", "?") for e in response.get("errors") or []) or "no data"
        raise OctopusGraphQLError(f"{name}: {messages}")
    return value


def parse_time(text: str) -> datetime:
    """Parse an API timestamp as an aware datetime."""
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


@dataclass(frozen=True)
class Event:
    """A flexibility event, from either API.

    Attributes:
        key: Unique id for de-duplication (``session:<id>`` or ``campaign:<code>``).
        kind: Display name, e.g. "Power Down" or "free_electricity".
        start: Start time.
        end: End time.
        reward_points: Octopoints per kWh (saving sessions), or ``None``.
        joined: Whether the account has opted in (``None`` when unknown, e.g. campaigns).
    """

    key: str
    kind: str
    start: datetime
    end: datetime
    reward_points: int | None = None
    joined: bool | None = None


@dataclass(frozen=True)
class Outcome:
    """The result of a joined saving session."""

    key: str
    kind: str
    start: datetime
    status: str
    points: int


@dataclass
class Snapshot:
    """Everything one run learned from Octopus."""

    upcoming: list[Event] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    points_balance: int | None = None
    #: The MPAN the saving-sessions sign-up is registered against (``None`` if not signed up).
    signed_up_mpan: str | None = None
    #: Which of the account's meters that is: ``import``, ``export`` or ``other`` (``None``: unknown).
    signed_up_meter: str | None = None


def parse_sessions(sessions: Mapping[str, Any], types: Iterable[str], now: datetime) -> Snapshot:
    """Upcoming events of the wanted ``types``, and results of joined events."""
    wanted = set(types)
    account = sessions.get("account") or {}
    joined = {int(e["eventId"]) for e in account.get("joinedEvents") or []}
    signed_up = (account.get("signedUpMeterPoint") or {}).get("mpan")
    snapshot = Snapshot(
        points_balance=account.get("tokenBalance"), signed_up_mpan=signed_up and str(signed_up)
    )
    for e in sessions.get("events") or []:
        end = parse_time(e["endAt"])
        if e["eventType"] in wanted and end > now:
            snapshot.upcoming.append(
                Event(
                    f"session:{e['id']}",
                    NAMES.get(e["eventType"], e["eventType"]),
                    parse_time(e["startAt"]),
                    end,
                    int(e["rewardPerKwhInOctoPoints"]),
                    int(e["id"]) in joined,
                )
            )
    for j in account.get("joinedEvents") or []:
        if j.get("eventStatus") == "DONE" and j.get("resultsStatus"):
            snapshot.outcomes.append(
                Outcome(
                    f"session:{j['eventId']}",
                    NAMES.get(j["eventType"], j["eventType"]),
                    parse_time(j["startAt"]),
                    str(j["resultsStatus"]),
                    int(j.get("rewardGivenInOctoPoints") or 0),
                )
            )
    return snapshot


def parse_campaign(slug: str, events: Mapping[str, Any], now: datetime) -> list[Event]:
    """Future events of one flexibility campaign."""
    out = []
    for edge in events.get("edges") or []:
        node = edge["node"]
        end = parse_time(node["endAt"])
        if end > now:
            out.append(
                Event(f"campaign:{node['code']}", slug.replace("_", " "), parse_time(node["startAt"]), end)
            )
    return out


@dataclass
class OctopusFlex:
    """Reads events from the two GraphQL APIs.

    Attributes:
        api_key: Account API key.
        account: Account number (``A-...``).
        mpan: Import MPAN (for campaign queries, and the meter saving sessions should use).
        post: GraphQL transport.
        export_mpans: The account's export MPANs, to recognise a sign-up on the wrong meter.
    """

    api_key: str
    account: str
    mpan: str
    post: Post = http_post
    export_mpans: tuple[str, ...] = ()

    def token(self) -> str:
        """Exchange the API key for a short-lived token."""
        response = self.post(MAIN, TOKEN_MUTATION, {"key": self.api_key}, "")
        return str(data(response, "obtainKrakenToken")["token"])

    def snapshot(self, types: Iterable[str], campaigns: Iterable[str], now: datetime) -> Snapshot:
        """Upcoming events and recent results, from both APIs."""
        token = self.token()
        sessions = data(
            self.post(BACKEND, SESSIONS_QUERY, {"account": self.account}, token), "savingSessions"
        )
        snapshot = parse_sessions(sessions, types, now)
        if snapshot.signed_up_mpan:
            snapshot.signed_up_meter = (
                "import"
                if snapshot.signed_up_mpan == self.mpan
                else "export"
                if snapshot.signed_up_mpan in self.export_mpans
                else "other"
            )
        for slug in campaigns:
            variables = {"account": self.account, "mpan": self.mpan, "slug": slug}
            try:
                events = data(
                    self.post(MAIN, CAMPAIGN_QUERY, variables, token), "customerFlexibilityCampaignEvents"
                )
            except OctopusGraphQLError as exc:  # e.g. not enrolled, or an unknown campaign slug
                log.warning("campaign %s: %s", slug, exc)
                continue
            snapshot.upcoming += parse_campaign(slug, events, now)
        return snapshot


def when(event: Event, now: datetime) -> str:
    """``"today 18:00-19:00"``, ``"tomorrow 13:00-14:00"`` or ``"Sat 1 Nov 11:00-12:00"`` (local time)."""
    start, end = event.start.astimezone(), event.end.astimezone()
    days = (start.date() - now.astimezone().date()).days
    day = {0: "today", 1: "tomorrow"}.get(days, f"{start:%a %-d %b}")
    return f"{day} {start:%H:%M}-{end:%H:%M}"


def announce(event: Event, now: datetime, points_per_pound: float) -> tuple[str, str, str]:
    """Notification for a newly announced event: (title, message, priority)."""
    title = f"{event.kind} {when(event, now)}"
    parts = []
    if event.reward_points:
        pence = event.reward_points / points_per_pound * 100
        verb = "use above" if event.kind == "Power Up" else "save below"
        reward = f"{event.reward_points} Octopoints (about {pence:.0f}p)"
        parts.append(f"Octopus pays {reward} per kWh you {verb} your usual level.")
    if event.joined:
        parts.append("You've joined it.")
    elif event.joined is False:
        parts.append("Not joined yet: opt in from the Octopus app or the invitation email.")
    if event.kind == "Power Down":
        parts.append("Keep the battery charged for that hour and avoid heavy appliances.")
    return title, " ".join(parts) or "A new event was announced.", "default"


def result_message(outcome: Outcome) -> tuple[str, str, str]:
    """Notification for the result of a joined session: (title, message, priority)."""
    day = f"{outcome.start.astimezone():%a %-d %b}"
    if outcome.status == "MISSING_READINGS":
        message = (
            f"{outcome.kind} on {day}: no reward - Octopus says it is missing meter readings for that hour. "
            "If this keeps happening, ask Octopus to check your smart meter data for saving sessions."
        )
    else:
        status = outcome.status.lower().replace("_", " ")
        message = f"{outcome.kind} on {day}: {outcome.points} Octopoints ({status})."
    return f"{outcome.kind} result", message, "low"


@dataclass
class State:
    """Event keys already announced and results already reported."""

    announced: list[str] = field(default_factory=list)
    reported: list[str] = field(default_factory=list)
    #: The wrong-meter problem that has been reported (empty when none is open).
    meter_alerted: str = ""
    #: Sessions already warned about a battery that will not last.
    battery_warned: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> State | None:
        """The saved state, or ``None`` on the very first run."""
        try:
            raw = json.loads(path.read_text())
            return cls(
                list(raw.get("announced", [])),
                list(raw.get("reported", [])),
                str(raw.get("meter_alerted", "")),
                list(raw.get("battery_warned", [])),
            )
        except (OSError, ValueError):
            return None

    def save(self, path: Path) -> None:
        """Write the state (keeping the most recent 500 keys of each kind)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "announced": self.announced[-500:],
                    "reported": self.reported[-500:],
                    "meter_alerted": self.meter_alerted,
                    "battery_warned": self.battery_warned[-100:],
                }
            )
        )


METER_PROBLEMS = {
    "export": "Your Octopus saving-sessions sign-up is registered against your EXPORT meter, which has no "
    "import readings, so every Power Down will come back as 'missing readings' with no reward. Ask "
    "Octopus to move the sign-up to your import MPAN.",
    "other": "Your Octopus saving-sessions sign-up is registered against a meter that isn't your import "
    "meter, so Power Down results may come back as 'missing readings'. Ask Octopus to check it.",
}


def meter_alerts(snapshot: Snapshot, state: State) -> list[tuple[str, str, str]]:
    """Report a sign-up on the wrong meter once, and say when it is fixed."""
    meter = snapshot.signed_up_meter
    if meter is None:
        return []  # not signed up, or not known this run
    problem = METER_PROBLEMS.get(meter, "")
    alerts = []
    if problem and state.meter_alerted != meter:
        alerts.append(("Octopus sessions: wrong meter", problem, "high"))
    elif not problem and state.meter_alerted:
        alerts.append(
            ("Octopus sessions: meter OK", "Your saving-sessions sign-up is now on your import meter.", "low")
        )
    state.meter_alerted = meter if problem else ""
    return alerts


@dataclass(frozen=True)
class SessionBattery:
    """How the battery is expected to cope with one session.

    Attributes:
        event: The session.
        soc_pct: State of charge when it was worked out.
        before: From now until the session starts.
        during: The session itself.
    """

    event: Event
    soc_pct: float
    before: Outlook
    during: Outlook


#: Works out the battery outlook for a session; ``None`` when there is not enough data.
BatteryCheck = Callable[[Event, datetime], SessionBattery | None]


def battery_target(snapshot: Snapshot, now: datetime, hours: float) -> Event | None:
    """The next joined Power Down that starts within ``hours`` (and hasn't started yet)."""
    for event in sorted(snapshot.upcoming, key=lambda e: e.start):
        if event.kind == "Power Down" and event.joined and now < event.start <= now + timedelta(hours=hours):
            return event
    return None


def battery_message(outlook: SessionBattery, now: datetime) -> tuple[str, str, str]:
    """Warning that the battery will not cover a session: (title, message, priority)."""
    event = outlook.event
    runs_out = outlook.before.runs_out or outlook.during.runs_out
    if runs_out is not None and runs_out <= outlook.before.start:
        state = "is already down to its reserve"
    else:
        timing = "before it starts" if outlook.before.runs_out else "during it"
        when_out = f" around {round_to_slot(runs_out):%H:%M}" if runs_out else ""
        state = f"will probably run down to its reserve{when_out}, {timing}"
    message = (
        f"The battery is at {outlook.soc_pct:.0f}% and {state}. That leaves about "
        f"{outlook.during.grid_kwh:.1f} kWh to come from the grid during the session, which counts "
        "against your saving. Put off heavy appliances (dryer, oven, washing, car) "
        f"until after {event.end.astimezone():%H:%M}."
    )
    return f"Battery may not last: {event.kind} {when(event, now)}", message, "default"


def battery_alerts(
    snapshot: Snapshot, state: State, now: datetime, check: BatteryCheck, hours: float, shortfall_kwh: float
) -> tuple[list[tuple[str, str, str]], SessionBattery | None]:
    """Warn once per session if the battery is not expected to cover it; also returns the outlook."""
    event = battery_target(snapshot, now, hours)
    if event is None:
        return [], None
    outlook = check(event, now)
    if outlook is None:
        return [], None
    alerts = []
    if outlook.during.grid_kwh >= shortfall_kwh and event.key not in state.battery_warned:
        state.battery_warned.append(event.key)
        alerts.append(battery_message(outlook, now))
    return alerts, outlook


def battery_display(outlook: SessionBattery | None) -> str:
    """The ``battery`` status field: ``lasts``, ``short 0.4 kWh`` or ``-``."""
    if outlook is None:
        return "-"
    grid = outlook.during.grid_kwh
    return f"short {grid:.1f} kWh" if grid >= 0.05 else "lasts"


def vm_battery_check(settings: Settings, vm_url: str) -> BatteryCheck:
    """A :data:`BatteryCheck` using VictoriaMetrics and the saved solar forecast."""

    def check(event: Event, now: datetime) -> SessionBattery | None:
        try:
            soc = vm_query(vm_url)(f"last_over_time({settings.soc_metric}[1h])", now.timestamp())
            if soc is None:
                log.warning("battery check: no recent %s", settings.soc_metric)
                return None
            _, curve = load_curve(settings.curve_file)
            profile = load_history(settings, vm_range(vm_url), now)
            battery = settings.battery
            slot = slot_floor(now)
            start, end = slot_floor(event.start), event.end.astimezone()
            before = outlook_between((slot, start), battery, curve, profile, battery.capacity_kwh * soc / 100)
            during = outlook_between((start, end), battery, curve, profile, before.end_kwh)
        except (OSError, ValueError) as exc:
            log.warning("battery check: %s", exc)
            return None
        return SessionBattery(event, soc, before, during)

    return check


def process(
    snapshot: Snapshot, state: State | None, now: datetime, points_per_pound: float = 800
) -> tuple[State, list[tuple[str, str, str]]]:
    """Decide what to send. On the first run, existing results are recorded silently (no backlog flood)."""
    first_run = state is None
    state = state or State()
    alerts = meter_alerts(snapshot, state)  # even on the first run: it is why results go missing
    for event in sorted(snapshot.upcoming, key=lambda e: e.start):
        if event.key not in state.announced:
            state.announced.append(event.key)
            alerts.append(announce(event, now, points_per_pound))
    for outcome in sorted(snapshot.outcomes, key=lambda o: o.start):
        if outcome.status.upper() in PENDING_RESULTS:
            continue  # Octopus is still working it out: report the final figure later
        if outcome.key not in state.reported:
            state.reported.append(outcome.key)
            if not first_run:
                alerts.append(result_message(outcome))
    return state, alerts


def _result_text(outcome: Outcome) -> str:
    if outcome.status == "MISSING_READINGS":
        return "missing readings"
    if outcome.status.upper() in PENDING_RESULTS:
        return "calculating"
    return f"{outcome.points} pts"


def display(snapshot: Snapshot, now: datetime, battery: SessionBattery | None = None) -> dict[str, str]:
    """Status fields for ``sessions.json`` (see ``docs/octopus-sessions.md``)."""
    upcoming = sorted(snapshot.upcoming, key=lambda e: e.start)
    nxt = upcoming[0] if upcoming else None
    recent = [o for o in snapshot.outcomes if now - o.start < timedelta(days=90)]
    last = max(snapshot.outcomes, key=lambda o: o.start, default=None)
    return {
        "next": f"{nxt.kind} {when(nxt, now)}" if nxt else "none announced",
        "reward": f"{nxt.reward_points} pts/kWh" if nxt and nxt.reward_points else "-",
        "joined": ("yes" if nxt.joined else "no") if nxt and nxt.joined is not None else "-",
        "last_result": _result_text(last) if last else "-",
        "missing_90d": f"{sum(o.status == 'MISSING_READINGS' for o in recent)} of {len(recent)}",
        "points": str(snapshot.points_balance) if snapshot.points_balance is not None else "-",
        "meter": {"import": "import", "export": "EXPORT (wrong)", "other": "other (wrong)"}.get(
            snapshot.signed_up_meter or "", "-"
        ),
        "battery": battery_display(battery),
    }


def load_key() -> str:
    """The API key from ``OCTOPUS_API_KEY_FILE`` or ``OCTOPUS_API_KEY``."""
    path = env_str("OCTOPUS_API_KEY_FILE", "")
    key = Path(path).read_text().strip() if path else env_str("OCTOPUS_API_KEY", "")
    if not key:
        raise ConfigError("set OCTOPUS_API_KEY_FILE or OCTOPUS_API_KEY")
    return key


def main() -> None:
    """Entry point: one check (meant for a 30-minute timer)."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    outputs = Outputs.from_env()
    config = json.loads(Path(env_str("OCTOPUS_CONFIG", "/etc/octopus/config.json")).read_text())
    mpan = next(str(m["mpan"]) for m in config["electricity"] if not m.get("export"))
    exports = tuple(str(m["mpan"]) for m in config["electricity"] if m.get("export"))
    flex = OctopusFlex(load_key(), str(config["account"]), mpan, export_mpans=exports)
    state_file = Path(env_str("SESSIONS_STATE_FILE", "/var/lib/octopus-sessions/state.json"))
    now = datetime.now(UTC)
    snapshot = flex.snapshot(
        env_str("SESSION_TYPES", "TURN_DOWN TURN_UP").split(),
        env_str("CAMPAIGNS", "free_electricity").split(),
        now,
    )
    state, alerts = process(snapshot, State.load(state_file), now, env_float("OCTOPOINTS_PER_POUND", 800))
    outlook = None
    if env_str("BATTERY_KWH", "") and outputs.vm_url:
        more, outlook = battery_alerts(
            snapshot,
            state,
            now,
            vm_battery_check(Settings.from_env(), outputs.vm_url),
            env_float("SESSION_BATTERY_HOURS", 8),
            env_float("SESSION_SHORTFALL_KWH", 0.2),
        )
        alerts += more
    notifier = Notifier(outputs.ntfy_url)
    for title, message, priority in alerts:
        log.info("%s: %s", title, message)
        notifier.send(title, message, priority=priority, tags="zap")
    state.save(state_file)
    write_status(
        outputs.status_dir,
        "sessions",
        display(snapshot, now, outlook) | {"checked": f"{datetime.now():%H:%M}"},
    )


if __name__ == "__main__":
    main()
