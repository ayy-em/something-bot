"""Remote download client tests against a mocked transport (no network)."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from something_really_bot.config import Settings
from something_really_bot.features.video_downloader.remote_client import (
    RemoteAuthError,
    RemoteDownloaderClient,
    RemoteDownloaderConfig,
    RemoteDownloaderConfigError,
    RemoteFileGoneError,
    RemoteFileTooLargeError,
    RemoteJobFailedError,
    RemoteQueueFullError,
    RemoteRejectedUrlError,
    RemoteTimeoutError,
    RemoteUnavailableError,
)

BASE = "https://downloader.example.com"
JOB_ID = "00000000-0000-0000-0000-000000000001"


def _config(**overrides: Any) -> RemoteDownloaderConfig:
    values: dict[str, Any] = {
        "base_url": BASE,
        "token": SecretStr("<secret>"),
        "access_client_id": None,
        "access_client_secret": None,
        "poll_interval_seconds": 2.0,
        "max_wait_seconds": 180.0,
        "max_filesize_mb": 50.0,
    }
    values.update(overrides)
    return RemoteDownloaderConfig(**values)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _json(status: int, body: Any, headers: dict[str, str] | None = None) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def _client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    config: RemoteDownloaderConfig | None = None,
    clock: _Clock | None = None,
) -> tuple[RemoteDownloaderClient, list[httpx.Request], _Clock]:
    seen: list[httpx.Request] = []
    clock = clock or _Clock()

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = RemoteDownloaderClient(
        config or _config(),
        transport=httpx.MockTransport(recording),
        sleep=clock.sleep,
        clock=clock,
    )
    return client, seen, clock


def _job(status: str, **extra: Any) -> dict[str, Any]:
    return {"job_id": JOB_ID, "status": status, "created_at": "2026-01-01T00:00:00Z", **extra}


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


def _settings(**env: Any) -> Settings:
    return Settings.model_construct(
        telegram_webhook_secret=SecretStr("x"),
        telegram_bot_token=SecretStr("tok"),
        downloader_api_url=env.get("url"),
        downloader_api_token=env.get("token"),
        downloader_cf_access_client_id=env.get("cid"),
        downloader_cf_access_client_secret=env.get("csecret"),
        downloader_poll_interval_seconds=2.0,
        downloader_max_wait_seconds=180.0,
        downloader_max_filesize_mb=50.0,
    )


def test_config_disabled_when_url_unset() -> None:
    assert RemoteDownloaderConfig.from_settings(_settings()) is None


def test_config_requires_token_when_url_set() -> None:
    with pytest.raises(RemoteDownloaderConfigError, match="DOWNLOADER_API_TOKEN"):
        RemoteDownloaderConfig.from_settings(_settings(url=BASE))


def test_config_requires_both_access_values() -> None:
    with pytest.raises(RemoteDownloaderConfigError, match="set together"):
        RemoteDownloaderConfig.from_settings(
            _settings(url=BASE, token=SecretStr("<secret>"), cid=SecretStr("id"))
        )


def test_config_rejects_relative_url_and_strips_slash() -> None:
    with pytest.raises(RemoteDownloaderConfigError):
        RemoteDownloaderConfig.from_settings(
            _settings(url="downloader.example.com", token=SecretStr("t"))
        )
    config = RemoteDownloaderConfig.from_settings(_settings(url=BASE + "/", token=SecretStr("t")))
    assert config is not None and config.base_url == BASE


def test_settings_reject_non_numeric_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOWNLOADER_POLL_INTERVAL_SECONDS", "soon")
    with pytest.raises(ValueError, match="downloader_poll_interval_seconds"):
        Settings()


def test_settings_blank_url_means_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOWNLOADER_API_URL", "  ")
    assert Settings().downloader_api_url is None


# --------------------------------------------------------------------------- #
# Headers
# --------------------------------------------------------------------------- #


async def test_access_headers_sent_when_configured() -> None:
    client, seen, _ = _client(
        lambda r: _json(202, _job("queued")),
        config=_config(
            access_client_id=SecretStr("fake-id.access"),
            access_client_secret=SecretStr("<secret>"),
        ),
    )
    await client.submit("https://www.instagram.com/reel/x/")
    headers = seen[0].headers
    assert headers["Authorization"] == "Bearer <secret>"
    assert headers["CF-Access-Client-Id"] == "fake-id.access"
    assert headers["CF-Access-Client-Secret"] == "<secret>"


async def test_access_headers_absent_when_not_configured() -> None:
    client, seen, _ = _client(lambda r: _json(202, _job("queued")))
    job = await client.submit("https://www.instagram.com/reel/x/")
    assert job.job_id == JOB_ID
    assert "CF-Access-Client-Id" not in seen[0].headers
    assert "CF-Access-Client-Secret" not in seen[0].headers
    body = json.loads(seen[0].content)
    assert body == {
        "url": "https://www.instagram.com/reel/x/",
        "options": {"max_filesize_mb": 50.0},
    }


# --------------------------------------------------------------------------- #
# Submit
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("response", "exc"),
    [
        (_json(400, {"detail": "Invalid URL: nope"}), RemoteRejectedUrlError),
        (_json(401, {"detail": "bad token"}), RemoteAuthError),
        (_json(429, {"detail": "queue full"}, {"Retry-After": "30"}), RemoteQueueFullError),
        (httpx.Response(302, headers={"Location": "https://login.example.com"}), RemoteAuthError),
        (httpx.Response(403, html="<html>denied</html>"), RemoteAuthError),
        (httpx.Response(200, text="hello"), RemoteAuthError),
        (httpx.Response(502, html="<html>bad gateway</html>"), RemoteUnavailableError),
        (httpx.Response(530, html="<html>origin down</html>"), RemoteUnavailableError),
        (_json(500, {"detail": "boom"}), RemoteUnavailableError),
    ],
)
async def test_submit_error_mapping(response: httpx.Response, exc: type[Exception]) -> None:
    client, _, _ = _client(lambda r: response)
    with pytest.raises(exc):
        await client.submit("https://www.instagram.com/reel/x/")


async def test_redirects_are_not_followed() -> None:
    client, seen, _ = _client(
        lambda r: httpx.Response(302, headers={"Location": f"{BASE}/elsewhere"})
    )
    with pytest.raises(RemoteAuthError):
        await client.submit("https://www.instagram.com/reel/x/")
    assert len(seen) == 1


async def test_network_error_is_unavailable() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dns", request=request)

    client, _, _ = _client(boom)
    with pytest.raises(RemoteUnavailableError):
        await client.submit("https://www.instagram.com/reel/x/")


async def test_429_retries_once_after_retry_after() -> None:
    responses = [
        _json(429, {"detail": "full"}, {"Retry-After": "30"}),
        _json(202, _job("queued")),
    ]
    client, seen, clock = _client(lambda r: responses.pop(0))
    job = await client.submit_with_retry("https://x.example/", deadline=clock.now + 180)
    assert job.job_id == JOB_ID
    assert clock.sleeps == [30.0]
    assert len(seen) == 2


async def test_429_without_budget_raises() -> None:
    client, seen, clock = _client(lambda r: _json(429, {"detail": "full"}, {"Retry-After": "30"}))
    with pytest.raises(RemoteQueueFullError):
        await client.submit_with_retry("https://x.example/", deadline=clock.now + 10)
    assert len(seen) == 1


# --------------------------------------------------------------------------- #
# Polling
# --------------------------------------------------------------------------- #


async def test_poll_through_queued_downloading_completed() -> None:
    statuses = ["queued", "downloading", "completed"]
    client, seen, clock = _client(
        lambda r: _json(200, _job(statuses.pop(0), filename="clip.mp4", duration=4.5))
    )
    job = await client.wait_for_completion(JOB_ID, deadline=clock.now + 180)
    assert job.status == "completed"
    assert job.filename == "clip.mp4"
    assert job.duration == 4.5
    assert clock.sleeps == [2.0, 2.0]
    assert all(r.url.path == f"/api/v1/jobs/{JOB_ID}" for r in seen)


async def test_poll_failed_job_carries_error_code() -> None:
    client, _, clock = _client(
        lambda r: _json(200, _job("failed", error="private", error_code="login_required"))
    )
    with pytest.raises(RemoteJobFailedError) as info:
        await client.wait_for_completion(JOB_ID, deadline=clock.now + 180)
    assert info.value.error_code == "login_required"


async def test_poll_timeout() -> None:
    client, seen, clock = _client(lambda r: _json(200, _job("queued")))
    with pytest.raises(RemoteTimeoutError):
        await client.wait_for_completion(JOB_ID, deadline=clock.now + 7)
    assert sum(clock.sleeps) == pytest.approx(7.0)
    assert len(seen) == 5


async def test_poll_expired_job_is_file_gone() -> None:
    client, _, clock = _client(lambda r: _json(404, {"detail": "not found"}))
    with pytest.raises(RemoteFileGoneError):
        await client.wait_for_completion(JOB_ID, deadline=clock.now + 180)


async def test_poll_tolerates_brief_outage() -> None:
    responses = [
        httpx.Response(502, html="<html/>"),
        _json(200, _job("completed")),
    ]
    client, _, clock = _client(lambda r: responses.pop(0))
    job = await client.wait_for_completion(JOB_ID, deadline=clock.now + 180)
    assert job.status == "completed"


async def test_poll_gives_up_after_repeated_outage() -> None:
    client, seen, clock = _client(lambda r: httpx.Response(530, html="<html/>"))
    with pytest.raises(RemoteUnavailableError):
        await client.wait_for_completion(JOB_ID, deadline=clock.now + 180)
    assert len(seen) == 3


# --------------------------------------------------------------------------- #
# File + delete
# --------------------------------------------------------------------------- #


async def test_fetch_file_streams_to_disk(tmp_path: Path) -> None:
    client, _, _ = _client(
        lambda r: httpx.Response(
            200,
            content=b"x" * 3000,
            headers={
                "Content-Type": "video/mp4",
                "Content-Disposition": 'attachment; filename="Some clip.mp4"',
            },
        )
    )
    fetched = await client.fetch_file(JOB_ID, tmp_path / "f.part", max_bytes=10_000)
    assert fetched.size_bytes == 3000
    assert fetched.filename_hint == "Some clip.mp4"
    assert (tmp_path / "f.part").read_bytes() == b"x" * 3000


@pytest.mark.parametrize("status", [404, 409])
async def test_fetch_file_gone(tmp_path: Path, status: int) -> None:
    client, _, _ = _client(lambda r: _json(status, {"detail": "gone"}))
    with pytest.raises(RemoteFileGoneError):
        await client.fetch_file(JOB_ID, tmp_path / "f.part", max_bytes=10_000)


async def test_fetch_file_html_is_auth_error(tmp_path: Path) -> None:
    client, _, _ = _client(lambda r: httpx.Response(200, html="<html>login</html>"))
    with pytest.raises(RemoteAuthError):
        await client.fetch_file(JOB_ID, tmp_path / "f.part", max_bytes=10_000)


async def test_fetch_file_over_cap(tmp_path: Path) -> None:
    client, _, _ = _client(
        lambda r: httpx.Response(200, content=b"x" * 2000, headers={"Content-Type": "video/mp4"})
    )
    with pytest.raises(RemoteFileTooLargeError):
        await client.fetch_file(JOB_ID, tmp_path / "f.part", max_bytes=1000)


async def test_delete_job_never_raises() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    client, seen, _ = _client(boom)
    await client.delete_job(JOB_ID)
    assert seen[0].method == "DELETE"


async def test_health_ok() -> None:
    client, seen, _ = _client(lambda r: _json(200, {"status": "ok", "version": "1.0.0"}))
    assert await client.health() is True
    assert seen[0].url.path == "/health"
