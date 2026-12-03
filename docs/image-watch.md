# image-watch

Once a day, a check of **which running containers have a newer image in their registry**. It looks
at what each container actually runs, so a pending update stays visible until the container is
recreated.

**Why:** update notifiers such as [Diun](https://crazymax.dev/diun/) compare a tag with the last
time they looked at the registry, and alert once when it changes. If that one alert is missed,
nothing says the container is still on the old image. This check catches that; it doesn't replace
Diun, which still tells you the same day.

Each run:

1. Reads the running containers from the Docker Engine API on its Unix socket, and the registry
   digests of the images they run.
2. Asks each image's registry what the tag points to now, with a `HEAD` request for the manifest
   (Docker Hub doesn't count these towards its pull limit). Anonymous tokens are fetched when the
   registry asks for one, so Docker Hub, `ghcr.io`, `lscr.io` and similar public registries work.
3. Counts a container as **behind** when the registry's digest isn't among its image's digests.

Images pinned by digest, and images built locally (no registry digest), are skipped. A registry that
can't be reached is logged and counted under `errors`; the container keeps its "behind since" date.

**Reminders:** when a container has been behind for `IMAGE_REMIND_DAYS` days, one normal-priority
alert lists everything behind on that host, with how long and its Compose directory. It repeats
every `IMAGE_REMIND_DAYS` days while anything is still behind. To update a container:

```sh
cd /opt/stacks/<stack> && docker compose pull && docker compose up -d
```

**Several hosts:** run it on each Docker host with its own `IMAGE_HOST` name and the same `VM_URL`.
Each writes `image_watch_*` metrics labelled with its host. The host that writes the status file
adds the other hosts' latest counts (from the last two days) to it, so one dashboard card covers all.

## Installing

The service needs read access to the Docker socket, which means membership of the `docker` group.
That is close to root access, so the example unit runs as its own throwaway user (`DynamicUser=yes`)
with only that group, rather than adding it to an account other tools share. Add a group that can
write `STATUS_DIR`, if you use one, under `SupplementaryGroups=`.

```sh
sudo cp examples/env/image-watch.env.example /etc/homelab-tools/image-watch.env   # then edit
sudo chmod 600 /etc/homelab-tools/image-watch.env
sudo cp examples/systemd/image-watch.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now image-watch.timer
```

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `IMAGE_HOST` | the hostname | Name for this host in alerts, metrics and the status file |
| `IMAGE_REMIND_DAYS` | `7` | Days behind before a reminder, and between reminders |
| `IMAGE_STATE_FILE` | `/var/lib/image-watch/state.json` | When each container was first seen behind |
| `DOCKER_SOCKET` | `/var/run/docker.sock` | Docker Engine API socket |
| `NTFY_URL`, `VM_URL`, `STATUS_DIR` | - | Outputs (see [installation](installation.md)) |

## Outputs

**Metrics** (label `host`): `image_watch_checked`, `image_watch_behind`, `image_watch_errors` and
`image_watch_oldest_days` (how long the longest-waiting container has been behind).

**Status** (`images.json`): `behind` (containers behind on all hosts), `hosts` (per host, e.g.
"ajax 1, pi500 0"), `containers` (this host's, e.g. "pihole (9 d)", or "all up to date"), `errors`
and `checked`.
