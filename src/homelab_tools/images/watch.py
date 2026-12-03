"""``image-watch``: list running containers whose image has a newer version in its registry.

Run daily from a timer. For each running container it compares the image the container runs with
what the image's tag points to in the registry now, and reports the containers that are behind.

Why: an update notifier such as Diun alerts once, when a tag changes in the registry. If that one
alert is missed, nothing says the container is still running the old image. This check looks at
what is actually running, so a pending update stays visible until the container is recreated.

* Containers are read from the Docker Engine API on its Unix socket (no Docker CLI needed).
* Registry lookups are ``HEAD`` requests for the tag's manifest, which Docker Hub does not count
  towards its pull rate limit. Anonymous tokens are fetched as the registry asks.
* Images pinned by digest, or with no registry digest (built locally), are skipped.
* An alert is sent when a container has been behind for ``IMAGE_REMIND_DAYS`` days, then again
  every ``IMAGE_REMIND_DAYS`` days while anything is still behind.
* Every host running this writes ``image_watch_*`` metrics labelled with its name; the status file
  also counts the other hosts' latest figures from VictoriaMetrics, so one dashboard card covers all.

Settings (environment): ``IMAGE_HOST``, ``IMAGE_REMIND_DAYS``, ``IMAGE_STATE_FILE``, ``DOCKER_SOCKET``,
``NTFY_URL``, ``VM_URL``, ``STATUS_DIR``.
"""

from __future__ import annotations

import http.client
import json
import logging
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from homelab_tools.common.config import ConfigError, Outputs, env_int, env_str
from homelab_tools.common.metrics import Sample, VictoriaMetrics, vm_query_by
from homelab_tools.common.notify import Notifier
from homelab_tools.common.status import write_status

log = logging.getLogger("image-watch")

DAY = 86400
ACCEPT = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
    )
)


@dataclass(frozen=True)
class ImageRef:
    """A parsed image reference such as ``pihole/pihole:latest``.

    Attributes:
        registry: Registry host (``docker.io`` for Docker Hub).
        repo: Repository path (``library/<name>`` for Docker Hub official images).
        tag: Tag; empty when the reference is pinned by digest.
    """

    registry: str
    repo: str
    tag: str

    @classmethod
    def parse(cls, ref: str) -> ImageRef | None:
        """Parse ``ref``; ``None`` for image IDs and references pinned by digest."""
        if ref.startswith("sha256:"):
            return None
        name, at, _ = ref.partition("@")
        first, slash, rest = name.partition("/")
        if slash and ("." in first or ":" in first or first == "localhost"):
            registry, path = first, rest
        else:
            registry, path = "docker.io", name
        path, _, tag = path.partition(":") if ":" in path.rsplit("/", 1)[-1] else (path, "", "")
        if registry == "docker.io" and "/" not in path:
            path = f"library/{path}"
        if at:
            return cls(registry, path, "")
        return cls(registry, path, tag or "latest")

    @property
    def key(self) -> str:
        """``registry/repo``, used to match a local image's repo digests."""
        return f"{self.registry}/{self.repo}"

    @property
    def api_host(self) -> str:
        """Host serving the registry API."""
        return "registry-1.docker.io" if self.registry == "docker.io" else self.registry


@dataclass(frozen=True)
class Container:
    """A running container.

    Attributes:
        name: Container name.
        image: The image reference it was created from.
        digests: Registry digests of the image it runs (``registry/repo@sha256:...`` entries).
        project_dir: Its Docker Compose project directory, if any.
    """

    name: str
    image: str
    digests: tuple[str, ...]
    project_dir: str = ""


#: ``ImageRef -> digest`` of what the tag points to in the registry now.
RegistryLookup = Callable[[ImageRef], str]


def running_digests(ref: ImageRef, digests: tuple[str, ...]) -> set[str]:
    """The digests in a local image's repo digests that belong to ``ref``'s repository."""
    found = set()
    for entry in digests:
        name, _, digest = entry.partition("@")
        parsed = ImageRef.parse(name)
        if parsed is not None and parsed.key == ref.key:
            found.add(digest)
    return found


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str) -> None:
        super().__init__("localhost", timeout=30)
        self.path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(30)
        sock.connect(self.path)
        self.sock = sock


def docker_get(socket_path: str, path: str) -> object:
    """GET ``path`` from the Docker Engine API and decode the JSON reply."""
    conn = _UnixHTTPConnection(socket_path)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise OSError(f"Docker API {path}: HTTP {resp.status}")
        return json.loads(body)
    finally:
        conn.close()


def list_containers(socket_path: str) -> list[Container]:
    """Running containers, with the repo digests of the images they run."""
    containers = []
    images: dict[str, tuple[str, ...]] = {}
    for item in docker_get(socket_path, "/containers/json"):  # type: ignore[attr-defined]
        image_id = item["ImageID"]
        if image_id not in images:
            info = docker_get(socket_path, f"/images/{image_id}/json")
            images[image_id] = tuple(info.get("RepoDigests") or ())  # type: ignore[attr-defined]
        labels = item.get("Labels") or {}
        containers.append(
            Container(
                name=item["Names"][0].lstrip("/"),
                image=item["Image"],
                digests=images[image_id],
                project_dir=labels.get("com.docker.compose.project.working_dir", ""),
            )
        )
    return containers


def _challenge(header: str) -> dict[str, str]:
    """Parameters of a ``WWW-Authenticate: Bearer realm=...,service=...,scope=...`` header."""
    return dict(re.findall(r'(\w+)="([^"]*)"', header))


def registry_digest(ref: ImageRef, timeout: float = 30) -> str:
    """The digest ``ref``'s tag points to now, from a ``HEAD`` request for its manifest."""
    url = f"https://{ref.api_host}/v2/{ref.repo}/manifests/{ref.tag}"
    headers = {"Accept": ACCEPT}
    for attempt in range(2):
        request = urllib.request.Request(url, method="HEAD", headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                digest = resp.headers.get("Docker-Content-Digest", "")
                if not digest:
                    raise OSError(f"{ref.key}: no digest in the registry's reply")
                return str(digest)
        except urllib.error.HTTPError as exc:
            if exc.code != 401 or attempt:
                raise OSError(f"{ref.key}:{ref.tag}: HTTP {exc.code}") from exc
            params = _challenge(exc.headers.get("WWW-Authenticate", ""))
            realm = params.pop("realm", "")
            if not realm:
                raise OSError(f"{ref.key}: registry wants a login") from exc
            params.setdefault("scope", f"repository:{ref.repo}:pull")
            with urllib.request.urlopen(f"{realm}?{urllib.parse.urlencode(params)}", timeout=timeout) as tok:
                data = json.load(tok)
            headers["Authorization"] = f"Bearer {data.get('token') or data.get('access_token')}"
    raise OSError(f"{ref.key}: no answer")  # pragma: no cover - the loop always returns or raises


@dataclass(frozen=True)
class Result:
    """One container's check.

    Attributes:
        container: The container.
        behind: Whether the registry has a newer image for its tag.
        error: Why it couldn't be checked (empty when it was).
    """

    container: Container
    behind: bool = False
    error: str = ""


def check(containers: list[Container], lookup: RegistryLookup) -> list[Result]:
    """Check each container once; the registry is asked once per image reference."""
    results = []
    cache: dict[ImageRef, str | Exception] = {}
    for c in containers:
        ref = ImageRef.parse(c.image)
        if ref is None or not ref.tag:
            continue  # pinned by digest or created from an image ID: nothing to update
        have = running_digests(ref, c.digests)
        if not have:
            continue  # built locally, or never pulled from this registry
        if ref not in cache:
            try:
                cache[ref] = lookup(ref)
            except (OSError, ValueError) as exc:
                cache[ref] = exc
        latest = cache[ref]
        if isinstance(latest, Exception):
            results.append(Result(c, error=str(latest)))
        else:
            results.append(Result(c, behind=latest not in have))
    return results


@dataclass
class State:
    """Kept between runs.

    Attributes:
        behind_since: Container name -> when it was first seen behind (epoch seconds).
        reminded: When the last reminder was sent (0: never).
    """

    behind_since: dict[str, float] = field(default_factory=dict)
    reminded: float = 0.0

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

    def update(self, results: list[Result], now: float) -> None:
        """Start the clock for newly behind containers and drop those that caught up or went away.

        A container that couldn't be checked keeps its clock.
        """
        behind = {r.container.name for r in results if r.behind}
        unknown = {r.container.name for r in results if r.error}
        for name in behind:
            self.behind_since.setdefault(name, now)
        for name in list(self.behind_since):
            if name not in behind and name not in unknown:
                del self.behind_since[name]


def days(seconds: float) -> int:
    """Whole days."""
    return int(seconds // DAY)


def reminder(
    host: str, results: list[Result], state: State, now: float, remind_days: int
) -> tuple[str, str] | None:
    """A reminder ``(title, message)`` if one is due, else ``None``.

    One is due when something has been behind for ``remind_days`` and no reminder was sent in the
    last ``remind_days``.
    """
    old = [
        r
        for r in results
        if r.behind and now - state.behind_since.get(r.container.name, now) >= remind_days * DAY
    ]
    if not old or now - state.reminded < remind_days * DAY:
        return None
    behind = sorted((r for r in results if r.behind), key=lambda r: state.behind_since[r.container.name])
    lines = []
    for r in behind:
        age = days(now - state.behind_since[r.container.name])
        where = f" ({r.container.project_dir})" if r.container.project_dir else ""
        lines.append(f"- {r.container.name}: {r.container.image}, {age} day{'s' if age != 1 else ''}{where}")
    plural = "s" if len(behind) != 1 else ""
    message = (
        f"{len(behind)} container{plural} on {host} still run{'s' if not plural else ''} an older image "
        "than the registry has:\n"
        + "\n".join(lines)
        + "\nUpdate with: docker compose pull && docker compose up -d"
    )
    return f"Container updates waiting on {host}", message


def metrics(host: str, results: list[Result], state: State, now: float) -> list[Sample]:
    """``image_watch_checked``, ``_behind``, ``_errors`` and ``_oldest_days`` for this host."""
    ages = [now - state.behind_since[r.container.name] for r in results if r.behind]
    return [
        Sample(
            "image_watch",
            {
                "checked": sum(not r.error for r in results),
                "behind": sum(r.behind for r in results),
                "errors": sum(bool(r.error) for r in results),
                "oldest_days": days(max(ages)) if ages else 0,
            },
            tags={"host": host},
        )
    ]


def display(
    host: str, results: list[Result], state: State, now: float, others: Mapping[str, float]
) -> dict[str, str]:
    """Status fields for ``images.json`` (see ``docs/image-watch.md``).

    ``others`` maps other hosts to how many containers are behind there (from VictoriaMetrics).
    """
    behind = sorted((r for r in results if r.behind), key=lambda r: state.behind_since[r.container.name])
    names = [f"{r.container.name} ({days(now - state.behind_since[r.container.name])} d)" for r in behind]
    total = len(behind) + int(sum(others.values()))
    per_host = {host: len(behind)} | {h: int(n) for h, n in others.items()}
    return {
        "behind": str(total),
        "hosts": ", ".join(f"{h} {n}" for h, n in sorted(per_host.items())),
        "containers": ", ".join(names) or "all up to date",
        "errors": str(sum(bool(r.error) for r in results)),
    }


def other_hosts(vm_url: str, host: str, now: float) -> dict[str, float]:
    """Containers behind on other hosts, from their latest ``image_watch_behind`` in the last 2 days."""
    if not vm_url:
        return {}
    try:
        found = vm_query_by(vm_url, "host")("last_over_time(image_watch_behind[2d])", now)
    except (OSError, ValueError, KeyError) as exc:
        log.warning("could not read other hosts from VictoriaMetrics: %s", exc)
        return {}
    return {h: n for h, n in found.items() if h and h != host}


def main() -> None:
    """Entry point: one run (meant for a daily timer)."""
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    outputs = Outputs.from_env()
    host = env_str("IMAGE_HOST", socket.gethostname())
    remind_days = env_int("IMAGE_REMIND_DAYS", 7)
    if remind_days < 1:
        raise ConfigError("IMAGE_REMIND_DAYS must be 1 or more")
    state_file = Path(env_str("IMAGE_STATE_FILE", "/var/lib/image-watch/state.json"))
    state = State.load(state_file)
    now = time.time()

    results = check(list_containers(env_str("DOCKER_SOCKET", "/var/run/docker.sock")), registry_digest)
    state.update(results, now)
    for r in results:
        if r.error:
            log.warning("%s: could not check: %s", r.container.name, r.error)
        elif r.behind:
            log.info("%s: behind (%s)", r.container.name, r.container.image)
    log.info(
        "%d checked, %d behind, %d errors",
        sum(not r.error for r in results),
        sum(r.behind for r in results),
        sum(bool(r.error) for r in results),
    )

    due = reminder(host, results, state, now, remind_days)
    if due is not None and Notifier(outputs.ntfy_url).send(*due, priority="default", tags="package"):
        state.reminded = now
    VictoriaMetrics(outputs.vm_url).write(metrics(host, results, state, now))
    state.save(state_file)
    others = other_hosts(outputs.vm_url, host, now)
    status = display(host, results, state, now, others) | {"checked": time.strftime("%a %H:%M")}
    write_status(outputs.status_dir, "images", status)


if __name__ == "__main__":
    main()
