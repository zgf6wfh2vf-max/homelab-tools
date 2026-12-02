# wifi-watch

A continuous check for **Wi-Fi freezes**: moments when an access point's radio stops passing
traffic for several seconds, so every device on that band goes silent at once. The internet, wired
devices and the other band carry on normally, so ordinary monitoring misses it. Users just see
video calls dropping for 10 seconds and print jobs crawling.

It pings a few always-on Wi-Fi devices once a second. Smart plugs on 2.4 GHz are ideal: they never
sleep, and they're spread around the house. When at least `WIFI_NEED` of them stop answering
together for `WIFI_MIN_S` seconds or more, that's counted as a freeze, because one device's fault
can't silence the others.

| What happens | Counted? |
|---|---|
| Two or more devices silent together for 5-60 s | Yes, a freeze |
| One device silent on its own (switched off, out of range) | No |
| Silences shorter than `WIFI_MIN_S` | No (ordinary lost packets) |
| Everything silent for longer than `WIFI_MAX_S` (router restart, power cut) | No (logged as an outage) |

When a freeze ends, the access point releases the traffic it held back, so replies that took
several seconds arrive in a burst. A reply slower than 2 s only shows the device answered back
then, not that it's answering now, so it doesn't end the freeze.

Devices don't all catch up at the same moment as a freeze ends, so one can look like two: three
devices silent, then two of them silent again a few seconds later. A freeze that starts within
20 s of the last one ending is counted as part of it. So each freeze is logged and counted
20 s after it ends.

**Why it exists:** a router firmware fault made its 2.4 GHz radio pause for 10-15 s roughly every
5 minutes, around the clock. Changing channel, turning off "Wi-Fi optimisation" and restarting
didn't help. Counting the freezes gives the provider hard evidence, and the alert below says when
their fix actually works.

## Alerts

Each finished day's count gives a verdict:

| Verdict | After a day with |
|---|---|
| freezing | `WIFI_BAD_DAY` freezes or more |
| clear | `WIFI_OK_DAY` freezes or fewer |

A day in between keeps the previous verdict. Only days watched from start to finish are judged:
the day the watch was started is not. The first verdict only sets the starting point. After that,
each change sends one alert:
- "Wi-Fi freezes have stopped": the day's count, and the average over the week before.
- "Wi-Fi freezes are back".

## Installing

Install the example unit (`examples/systemd/wifi-watch.service`) and settings file
(`examples/env/wifi-watch.env.example`), then:

```sh
sudo systemctl enable --now wifi-watch
journalctl -u wifi-watch -f     # each freeze is logged as it ends
```

It runs the system `ping`. On most Linux systems an ordinary user may ping, because
`net.ipv4.ping_group_range` allows it. The example unit also grants `CAP_NET_RAW` in case it
doesn't.

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `WIFI_HOSTS` | (required) | Space-separated addresses of two or more always-on devices on the band to watch |
| `WIFI_NEED` | `2` | How many must be silent together to count as a freeze |
| `WIFI_MIN_S` | `5` | Shortest silence that counts (seconds) |
| `WIFI_MAX_S` | `60` | Longer silences are outages or devices switched off, not freezes |
| `WIFI_BAD_DAY` | `24` | Freezes in a day that mean "freezing" (24 = one an hour) |
| `WIFI_OK_DAY` | `2` | Freezes in a day that mean "clear" |
| `WIFI_STATE_FILE` | `/var/lib/wifi-watch/state.json` | Daily counts and the current verdict |
| `NTFY_URL`, `VM_URL`, `STATUS_DIR` | - | Outputs (see [installation](installation.md)) |

## Outputs

**Metrics:**
- `wifi_freeze_s` and `wifi_freeze_hosts`: one sample per freeze, stamped when it began.
- `wifi_hosts_answering` and `wifi_freezes_today`: every minute.

`count_over_time(wifi_freeze_s[1d])` graphs freezes per day.

**Status** (`wifi.json`):
- `freezes_today` and `freezes_yesterday`.
- `last_freeze`: for example "Tue 09:41 (12 s)".
- `verdict`: "freezing", "clear", or "learning" before the first full day.
- `devices`: for example "3 of 3 answering".
- `checked`.
