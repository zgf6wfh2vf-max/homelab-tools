from __future__ import annotations

from pathlib import Path

import pytest

from homelab_tools.images.watch import (
    DAY,
    Container,
    ImageRef,
    Result,
    State,
    check,
    display,
    metrics,
    reminder,
    running_digests,
)

OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64
NOW = 1_800_000_000.0


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("pihole/pihole:latest", ImageRef("docker.io", "pihole/pihole", "latest")),
        ("busybox:stable", ImageRef("docker.io", "library/busybox", "stable")),
        ("grafana/grafana-oss", ImageRef("docker.io", "grafana/grafana-oss", "latest")),
        ("ghcr.io/owner/app:1.2", ImageRef("ghcr.io", "owner/app", "1.2")),
        ("registry.local:5000/team/app", ImageRef("registry.local:5000", "team/app", "latest")),
        (f"ghcr.io/owner/app@{OLD}", ImageRef("ghcr.io", "owner/app", "")),
        (f"sha256:{'c' * 64}", None),
    ],
)
def test_parse_image_refs(ref: str, expected: ImageRef | None) -> None:
    assert ImageRef.parse(ref) == expected


def test_running_digests_match_only_the_same_repository() -> None:
    ref = ImageRef.parse("busybox:stable")
    assert ref is not None
    digests = (f"busybox@{OLD}", f"ghcr.io/other/busybox@{NEW}")
    assert running_digests(ref, digests) == {OLD}


def container(name: str, image: str, digest: str = OLD) -> Container:
    repo = image.rsplit(":", 1)[0]
    return Container(name, image, (f"{repo}@{digest}",), f"/opt/stacks/{name}")


def test_check_compares_running_image_with_registry() -> None:
    asked: list[str] = []

    def lookup(ref: ImageRef) -> str:
        asked.append(ref.repo)
        if ref.repo == "owner/broken":
            raise OSError("HTTP 404")
        return NEW if ref.repo == "pihole/pihole" else OLD

    containers = [
        container("pihole", "pihole/pihole:latest"),
        container("kuma", "louislam/uptime-kuma:2"),
        container("kuma-2", "louislam/uptime-kuma:2"),  # same image: the registry is asked once
        container("broken", "ghcr.io/owner/broken:latest"),
        Container("local", "my-build:latest", ()),  # built locally: skipped
        Container("pinned", f"ghcr.io/owner/app@{OLD}", (f"ghcr.io/owner/app@{OLD}",)),  # skipped
    ]
    results = {r.container.name: r for r in check(containers, lookup)}
    assert set(results) == {"pihole", "kuma", "kuma-2", "broken"}
    assert results["pihole"].behind
    assert not results["kuma"].behind
    assert results["broken"].error == "HTTP 404"
    assert sorted(asked) == ["louislam/uptime-kuma", "owner/broken", "pihole/pihole"]


def test_state_keeps_the_clock_until_caught_up(tmp_path: Path) -> None:
    pihole, kuma = container("pihole", "pihole/pihole:latest"), container("kuma", "louislam/uptime-kuma:2")
    state = State()
    state.update([Result(pihole, behind=True), Result(kuma)], NOW)
    state.update([Result(pihole, behind=True), Result(kuma, behind=True)], NOW + DAY)
    assert state.behind_since == {"pihole": NOW, "kuma": NOW + DAY}
    state.update([Result(pihole, error="timeout"), Result(kuma)], NOW + 2 * DAY)  # unknown: keep
    assert state.behind_since == {"pihole": NOW}
    state.update([], NOW + 3 * DAY)  # container gone
    assert state.behind_since == {}

    path = tmp_path / "state.json"
    State({"pihole": NOW}, NOW).save(path)
    assert State.load(path) == State({"pihole": NOW}, NOW)
    assert State.load(tmp_path / "missing.json") == State()


def test_reminder_after_a_week_then_weekly() -> None:
    pihole, kuma = container("pihole", "pihole/pihole:latest"), container("kuma", "louislam/uptime-kuma:2")
    results = [Result(pihole, behind=True), Result(kuma, behind=True)]
    state = State({"pihole": NOW, "kuma": NOW + 5 * DAY})
    assert reminder("ajax", results, state, NOW + 6 * DAY, 7) is None
    due = reminder("ajax", results, state, NOW + 7 * DAY, 7)
    assert due is not None
    title, message = due
    assert title == "Container updates waiting on ajax"
    assert "2 containers on ajax still run an older image" in message
    assert message.index("pihole: pihole/pihole:latest, 7 days (/opt/stacks/pihole)") < message.index("kuma:")
    assert "kuma: louislam/uptime-kuma:2, 2 days" in message
    state.reminded = NOW + 7 * DAY
    assert reminder("ajax", results, state, NOW + 13 * DAY, 7) is None
    assert reminder("ajax", results, state, NOW + 14 * DAY, 7) is not None


def test_one_container_reminder_wording() -> None:
    results = [Result(container("pihole", "pihole/pihole:latest"), behind=True)]
    due = reminder("ajax", results, State({"pihole": NOW - 8 * DAY}), NOW, 7)
    assert due is not None
    assert "1 container on ajax still runs an older image" in due[1]


def test_metrics_and_display() -> None:
    pihole, kuma = container("pihole", "pihole/pihole:latest"), container("kuma", "louislam/uptime-kuma:2")
    broken = container("broken", "ghcr.io/owner/broken:latest")
    results = [Result(pihole, behind=True), Result(kuma), Result(broken, error="timeout")]
    state = State({"pihole": NOW - 3 * DAY})
    (sample,) = metrics("ajax", results, state, NOW)
    assert sample.tags == {"host": "ajax"}
    assert sample.fields == {"checked": 2, "behind": 1, "errors": 1, "oldest_days": 3}
    assert display("ajax", results, state, NOW, {"pi500": 2.0}) == {
        "behind": "3",
        "hosts": "ajax 1, pi500 2",
        "containers": "pihole (3 d)",
        "errors": "1",
    }
    assert display("ajax", [Result(kuma)], State(), NOW, {})["containers"] == "all up to date"


class FakeResponse:
    def __init__(self, headers: dict[str, str] | None = None, body: bytes = b"") -> None:
        self.headers = headers or {}
        self.body = body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self, *args: object) -> bytes:
        return self.body


def test_registry_digest_fetches_an_anonymous_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import email.message
    import urllib.error
    import urllib.request

    from homelab_tools.images import watch

    calls: list[str] = []

    def fake_urlopen(request: urllib.request.Request | str, timeout: float = 0) -> FakeResponse:
        url = request if isinstance(request, str) else request.full_url
        calls.append(url)
        if url.startswith("https://auth.example/token"):
            assert "scope=repository%3Apihole%2Fpihole%3Apull" in url
            return FakeResponse(body=b'{"token": "t0k"}')
        assert isinstance(request, urllib.request.Request)
        if request.get_header("Authorization") != "Bearer t0k":
            headers = email.message.Message()
            headers["WWW-Authenticate"] = (
                'Bearer realm="https://auth.example/token",service="registry.docker.io"'
            )
            raise urllib.error.HTTPError(url, 401, "Unauthorized", headers, None)
        assert request.get_method() == "HEAD"
        return FakeResponse({"Docker-Content-Digest": NEW})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ref = ImageRef.parse("pihole/pihole:latest")
    assert ref is not None
    assert watch.registry_digest(ref) == NEW
    assert calls[0] == "https://registry-1.docker.io/v2/pihole/pihole/manifests/latest"
    assert len(calls) == 3


def test_list_containers_reads_the_docker_api(monkeypatch: pytest.MonkeyPatch) -> None:
    from homelab_tools.images import watch

    replies: dict[str, object] = {
        "/containers/json": [
            {
                "Names": ["/pihole"],
                "Image": "pihole/pihole:latest",
                "ImageID": "sha256:img1",
                "Labels": {"com.docker.compose.project.working_dir": "/opt/stacks/pihole"},
            },
            {"Names": ["/other"], "Image": "pihole/pihole:latest", "ImageID": "sha256:img1", "Labels": None},
        ],
        "/images/sha256:img1/json": {"RepoDigests": [f"pihole/pihole@{OLD}"]},
    }
    asked: list[str] = []

    def fake_get(socket_path: str, path: str) -> object:
        asked.append(path)
        return replies[path]

    monkeypatch.setattr(watch, "docker_get", fake_get)
    found = watch.list_containers("/var/run/docker.sock")
    assert found == [
        Container("pihole", "pihole/pihole:latest", (f"pihole/pihole@{OLD}",), "/opt/stacks/pihole"),
        Container("other", "pihole/pihole:latest", (f"pihole/pihole@{OLD}",), ""),
    ]
    assert asked.count("/images/sha256:img1/json") == 1
