# Changelog

## 0.19.1

* `ad5x-monitor`: when a poll fails mid-print, the monitor now pings the printer. If it answers, the
  printer is on and only busy (the touch screen, a slicer or a phone app holding its single control
  connection), so the job is kept and nothing counts towards "went offline mid-print". The alert now
  needs 3 failed polls in a row *with no ping reply*. The journal records which it was, so a
  drop-out can be told apart from a busy printer afterwards.

## 0.19.0

* New `image-watch`: once a day, lists running containers whose image has a newer version in its
  registry (a `HEAD` request per image, which Docker Hub doesn't count towards its pull limit). It
  sends a reminder when one has been behind for a week, then weekly. Diun alerts only once, when a
  tag changes. A missed alert had left Pi-hole three weeks behind, and three other containers were
  found behind on the first run. Metrics are labelled by host, and the status file covers every
  host that reports to the same VictoriaMetrics.

* Packaging: the licence is now an SPDX expression (`license = "MIT"` with `license-files`), which
  needs setuptools 77 or later, and the deprecated licence classifier is gone. CI sets git's default
  branch name before checkout, which silences git's hint about it.

* `examples/keepalived/keepalived-notify-ntfy`: when the node holding the shared DNS address fails
  its health check, the script now checks for up to 6 s whether the other Pi-hole has taken the
  address and answers on it. If so, it sends a normal-priority "DNS moved to the other Pi-hole"
  instead of a high-priority failover. This was a false alarm at the end of every primary reboot.
  It needs the new `DNS_VIP` setting (and `CHECK_NAME`).

## 0.18.1

* `wifi-watch` no longer counts one freeze twice. As a freeze ended, devices caught up unevenly,
  and about one freeze in seven was logged again as a second, shorter one a few seconds later. A
  freeze that starts within 20 s of the last one ending is now part of it, so each freeze is
  logged and counted 20 s after it ends.

## 0.18.0

* New `wifi-watch`: pings a few always-on Wi-Fi devices once a second and counts *freezes*, when
  two or more go silent together for 5-60 s (the access point's radio stalling, rather than one
  device). Daily counts, a `wifi.json` status, metrics per freeze, and an alert when a day goes
  from "freezing" to "clear" (a router fix has landed) or back. It was written after a router's
  2.4 GHz radio froze for 10-15 s every ~5 minutes; that broke video calls and stalled printing
  while the internet looked fine.

* `examples/keepalived/keepalived-notify-ntfy`: a failed health check on the standby (the node not
  holding the shared address) now sends a normal-priority "Backup DNS check failed - DNS was
  unaffected" instead of the high-priority "gave up the shared DNS address", which wrongly implied
  a failover. The script keeps the last state in `/run/keepalived-dns.state`.

## 0.17.3

* `octopus-sessions` retries a request that times out, can't connect or gets a server error (HTTP
  5xx): up to three tries, 5 s apart, with a 60 s timeout (was one try, 30 s). On 18 Nov a single
  slow answer failed the run and raised a failed-service alert.

## 0.17.2

* `weekly-report`: a change under half a percent shows as "0%" in `weekly.json`, not "-0%".

## 0.17.1

* `usage-watch`: a "Slow to warm up" alert says whether the other rooms warmed up normally that
  morning (pointing to the slow room itself: a door left open, a sticking radiator valve) or were
  slow too (pointing to the boiler's flow temperature or weather curve).
* `weekly-report`: the heating line gives each room's last-degree change separately ("Downstairs
  40% slower, Upstairs about the same"), so one slow room no longer hides in an average;
  `warmup_change` likewise.

## 0.17.0

* `weekly-report` has a heating line: gas against what the weather predicted (from `usage-watch`),
  how quickly rooms' last degree warmed up compared with the fortnight before, warm-ups that never
  reached the target, the coldest day, and peak humidity / damp hours. New `weekly.json` fields
  `gas_vs_weather`, `warmup_change`, `coldest` and `damp`.
* `usage-watch`: a warm-up whose target was lowered before the room got there, sooner than the zone
  usually takes to warm up (tado's Away mode, or the heating turned down), is *cut short*: no "Slow to
  warm up" alert, "cut short" in the status, a new `heating_warmup_cut_short` metric, and the weekly
  report doesn't count it as missed.

## 0.16.1

* `solar-forecast` rides out a short Forecast.Solar outage: if the request still fails after its
  retry but the saved forecast is under `FORECAST_STALE_HOURS` (3) old, it logs a warning and
  keeps that forecast instead of failing the run (and raising a failed-service alert). A longer
  outage still fails.

## 0.16.0

* `tado-monitor`: damp warning when a room stays at 70% humidity or more for 3 hours, with the
  room's dew point and what to do, and a "back to normal" message under 65% (`DAMP_HUMIDITY_PCT`,
  `DAMP_HOURS`, `DAMP_CLEAR_PCT`). New `damp` status field; the heating dashboard's humidity
  chart marks 70%.
* `pihole-threat-alert` alerts on *every* lookup of a threat-list domain and says whether Pi-hole
  blocked it. One it allowed is sent at urgent priority as "Threat DNS lookup NOT blocked".
  Previously only gravity-blocked lookups alerted, so an allowlisted or not-yet-blocked domain went
  unnoticed. All of Pi-hole's blocked statuses (regex, denylist, upstream, ...) now count as
  blocked, and `--report` shows how many lookups were allowed.

## 0.15.3

* `usage-watch`: warm-ups are compared by their last degree (from 1 °C short of the target until
  the room reaches it) instead of the whole warm-up, so a colder start on a frosty morning isn't
  reported as slow. New metric `heating_warmup_last_min`; the `warmup_<zone>` status shows both,
  e.g. "2h 56m · last °C 1h 10m (usual 1h 05m)".

## 0.15.2

* `octopus-setup` reads the API key from `OCTOPUS_API_KEY_FILE`, like the other Octopus tools,
  so the key stays off the command line.
* Docs: a safer, complete README quick start (service user, private settings, and how to keep it
  safe). Secrets are added with `sudoedit` instead of on the command line or in shell history; the
  Octopus meter config is created private; the example `.env` files all use
  `/etc/homelab-tools/octopus.json`.

## 0.15.1

* `restic-restore-test` and `pihole-threat-alert` close their SQLite connections, and the
  `opencanary-ntfy` log follower closes its file when stopped (Python 3.13 `ResourceWarning`s).
* CI: `actions/checkout` and `actions/setup-python` v7 (Node 24; no more `punycode` deprecation
  warning).

## 0.15.0

* `usage-watch`: heating warm-up check. Each time a tado zone's target is raised, it measures how
  long the room takes to reach it, writes `heating_warmup_min{zone}` and friends to VictoriaMetrics,
  and alerts when a warm-up takes 1.5x the zone's usual and 45 minutes longer, or never gets there
  (`WARMUP_FACTOR`, `WARMUP_MIN_EXTRA_MIN`, `WARMUP_CHECK`). New `usage.json` fields `warmup_when`
  and `warmup_<zone>`.
* Grafana Heating dashboard: "Warm-up time after the heating comes on".

## 0.14.0

* `usage-watch`: writes the last 60 days of used and expected gas to VictoriaMetrics
  (`usage_gas_kwh`, `usage_gas_expected_kwh`, `usage_gas_outside_c`; `GAS_CHART_DAYS`). Each day is
  compared with a model fitted only to earlier days, so a lasting heating change shows up.
* Grafana Heating dashboard: "Gas used vs expected for the weather", the daily difference in kWh, and
  the past week against expected (%).

## 0.13.1

* `internet-monitor speedtest`: a failed test (e.g. Cloudflare answering `502 Bad Gateway`) is tried
  once more a minute later instead of losing that measurement.

## 0.13.0

* `octopus-sessions`: optional battery check. For a joined Power Down starting within 8 hours, it
  simulates the battery from its current charge (the `battery-check` model: typical house use per
  half-hour and the saved solar forecast) and warns once if the session would need grid power. New
  status field `battery`; turned on by setting `BATTERY_KWH` and `VM_URL`.
* `battery-check`: the simulation can start from any charge at any half-hour (`outlook_between`).

## 0.12.1

* `solar-forecast`: a dropped connection or 5xx from Forecast.Solar is retried once after 30
  seconds instead of failing the run (which showed up as a failed unit and a `host-health` alert).
  Rate-limit and other client errors are not retried.

## 0.12.0

* `octopus-sessions`: checks which meter the saving-sessions sign-up is registered against, and
  sends one high-priority alert if it's the export meter (or any meter other than the import one).
  A sign-up on the export meter makes every Power Down come back as "missing readings". New status
  field `meter`.

## 0.11.0

* `weekly-report` and `usage-watch`: dashboard fields say why they're empty: "part week" or
  "first week" for a change with nothing comparable, and "learning" with the start date for the
  always-on electricity check.
* `usage-watch`: the gas fields in `usage.json` no longer vanish on a run with no new gas day to
  check; the last result is kept in the state file.
* `powerline-monitor`: before calling a link slow, and while a slow-link problem is open, it pushes
  traffic across and reads the adapters again. An adapter only re-measures a direction while
  traffic flows, so a quiet link could keep a stale low figure (and an open alert) for hours.

## 0.10.0

* `host-health` records its readings in VictoriaMetrics (when `VM_URL` is set): CPU temperature,
  fan speed, throttling, under-voltage, memory, SD-card writes, failed units and open problems.
* New example Grafana dashboard `server.json` graphing them.

## 0.9.0

* New `ipv6-watch`: alerts when a router starts announcing IPv6 or a DNS server other than yours.
  Phones then bypass Pi-hole, and local names open the router's page. ISP routers often turn IPv6
  back on after a restart or firmware update.

## 0.8.1

* `octopus-sessions`: a joined session's result is reported only once Octopus has finished
  calculating it. Before, a "0 Octopoints (calculating)" message could arrive an hour after the
  session, and the real figure never followed.

## 0.8.0

* New `internet-monitor`: a broadband watch every 30 s that reports each outage when the line comes
  back, saying whether the router stayed up (broadband fault) or not (home network); Cloudflare
  speed tests four times a day, with an alert after three slow tests in a row; a monthly report
  with a full list of outages and tests to send to your provider.
* `weekly-report`: new "Systems" line covering internet outages and speed, powerline speed, battery
  health, server problems and the last restore test.
* New example Grafana dashboard `network.json`: internet and router timeline, latency, speed tests,
  powerline link speed, lost MAPs and adapter status.

## 0.7.0

* New `powerline-monitor`: reads devolo Magic adapters' status files for link speed in each
  direction, offline adapters, lost links and links running at under half their usual speed, plus
  restarts and firmware changes. Read-only; no devolo software needed.

## 0.6.0

* New `solar-health`: daily dead-string and string-balance checks (each string against the other),
  a week of generation against the forecast, and battery state-of-health alerts; counts cycles.
* New `scripts/ssh-login-alert`: PAM hook that sends an ntfy alert for every SSH login, in the
  background so logins are never delayed; allow-list and labels for known sources.
* Example solar dashboard: power per string, battery health over a year, battery cycles.

## 0.5.0

* New `octopus-sessions`: announces Power Down / Power Up sessions (backend `savingSessions`) and
  free-electricity / regional Power-up campaign events, says whether you joined, and reports each
  joined session's result, including `MISSING_READINGS` (no reward calculated).

## 0.4.0

* New `tariff-compare`: monthly comparison of other Octopus tariffs on your actual half-hourly use,
  moving battery/EV charging to each tariff's cheapest night slots; new tariffs at today's prices;
  reports when fixed deals end.
* New `usage-watch`: gas against a degree-day model of your house fitted to a year of data
  (Open-Meteo temperatures), and a two-day always-on electricity load check.
* New `host-health`: heat, under-voltage and throttling, failed systemd units, memory, disks, SD-card
  writes and pending reboots, each with a delay before alerting and an "OK again" when it clears.

## 0.3.1

* `octopus-collector`: the solar saving is only shown for days fully covered by house-use data. The
  first day of inverter monitoring compared a whole day's bill with part of a day's use.
* `weekly-report`: the solar change also needs two weeks with all 7 days of solar data.

## 0.3.0

* New `battery-check`: a morning alert if the home battery did not charge in the cheap window, and an
  evening heads-up when a half-hourly simulation of tomorrow (house-use profile, solar forecast
  curve, battery reserve and losses) says the house will buy at the peak rate.
* `solar-forecast`: saves the latest full forecast curve (`FORECAST_CURVE_FILE`) for other tools.
* `vm_query` / `vm_range` moved to `common.metrics` for reuse.
* New `restic-restore-test`: restores a random sample of files from the newest restic snapshot
  and checks them (size, byte-for-byte against unchanged originals, SQLite `quick_check`), with a
  monthly timer, ntfy alerts and a status file.

## 0.2.4

* `ad5x-monitor`: only report "offline mid-print" after 3 failed polls in a row. The printer refuses
  about one poll in 15 while printing (one control connection at a time), which caused false
  alerts and restarted the job tracking.

## 0.2.3

* Daily values (`forecast_solar_day_kwh`, `octopus_standing_p`) are stamped at local noon instead of
  midnight: in summer, local midnight is 23:00 UTC the previous day, so daily charts showed them on
  the wrong day (e.g. Sunday's forecast in Saturday's bar).

## 0.2.2

* `weekly-report`: the dashboard change fields also skip incomplete weeks.

## 0.2.1

* `weekly-report`: only compare with the previous week when both weeks have complete cost data;
  "1 day recorded" grammar.
* Example dashboards: dashed forecast line on the power chart and forecast bars on daily energy.

## 0.2.0

* New `solar-forecast`: Forecast.Solar estimate for today and tomorrow, status file and a daily
  forecast curve for comparing with actual generation.
* New `weekly-report`: Monday-to-Sunday energy summary (bill, solar, battery, car, off-peak share,
  gas, heating) with week-on-week changes, sent via ntfy.

## 0.1.1

* `podpoint-monitor`: reuse one Pod Point sign-in (also across restarts) instead of creating a new
  session at every hourly token refresh, which made Pod Point send a "new sign-in" email each time.

## 0.1.0 - initial release

* `octopus-collector` / `octopus-setup`: half-hourly Octopus Energy usage priced at the exact tariff
  rate, standing charges, off-peak split, solar-saving estimate, 30-day chunked fetching.
* `solis-monitor`: local Modbus TCP monitor for Solis hybrid inverters with fault alerts.
* `ad5x-monitor`: FlashForge AD5X job tracking with "offline mid-print" detection.
* `tado-monitor` / `tado-auth`: device-flow login with rotating tokens, battery and offline alerts.
* `podpoint-monitor`: real charger state and session tracking (unofficial API).
* `pihole-threat-alert`: alerts on lookups of threat-list domains.
* `opencanary-ntfy`: rate-limited honeypot alerts.
* `sqlite-snapshot-backup`: hard-link snapshots with consistent SQLite copies.
* Examples: systemd units, settings files, Grafana dashboards, Homepage layout, keepalived failover.
