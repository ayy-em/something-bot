"""Async client for the optional remote download service.

Implements the service's job API (submit → poll → fetch file → delete)
and folds every failure into a small set of typed exceptions so the
handler can map them to one user-facing message each. Nothing in here
knows about Telegram.

Every ``/api/v1/*`` call carries the bearer token, plus the access
client id/secret headers when both are configured. Redirects are never
followed: an access gateway in front of the service answers a bad or
missing access header with a redirect or an HTML page, so anything that
is not the JSON (or file) we asked for is an auth/config error.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from something_really_bot.config import Settings
from something_really_bot.logging import get_logger

_logger = get_logger(__name__)

# API calls are small JSON exchanges; the file transfer gets a long read.
_API_TIMEOUT = httpx.Timeout(10.0)
_FILE_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=10.0, pool=10.0)
_RETRY_AFTER_DEFAULT_SECONDS = 30.0
# Consecutive transient poll failures tolerated before giving up early.
_MAX_POLL_TRANSIENT_FAILURES = 3
_CHUNK_SIZE = 1024 * 1024

_GATEWAY_DOWN_STATUSES = frozenset({502, 503, 504, 530})


class RemoteDownloaderConfigError(ValueError):
    """The remote download settings are incomplete or inconsistent."""


@dataclass(frozen=True)
class RemoteDownloaderConfig:
    """Validated settings for :class:`RemoteDownloaderClient`."""

    base_url: str
    token: SecretStr
    access_client_id: SecretStr | None
    access_client_secret: SecretStr | None
    poll_interval_seconds: float
    max_wait_seconds: float
    max_filesize_mb: float

    @classmethod
    def from_settings(cls, settings: Settings) -> "RemoteDownloaderConfig | None":
        """Build the config, or ``None`` when the feature is disabled.

        Raises:
            RemoteDownloaderConfigError: the settings are set but unusable.
                Messages name variables only, never their values.
        """
        url = settings.downloader_api_url
        if not url:
            return None
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise RemoteDownloaderConfigError("DOWNLOADER_API_URL must be an absolute http(s) URL")
        if parts.query or parts.fragment or parts.username or parts.password:
            raise RemoteDownloaderConfigError(
                "DOWNLOADER_API_URL must not contain credentials, a query or a fragment"
            )
        token = settings.downloader_api_token
        if token is None or not token.get_secret_value():
            raise RemoteDownloaderConfigError(
                "DOWNLOADER_API_TOKEN is required when DOWNLOADER_API_URL is set"
            )
        client_id = settings.downloader_cf_access_client_id
        client_secret = settings.downloader_cf_access_client_secret
        if (client_id is None) != (client_secret is None):
            raise RemoteDownloaderConfigError(
                "DOWNLOADER_CF_ACCESS_CLIENT_ID and DOWNLOADER_CF_ACCESS_CLIENT_SECRET "
                "must be set together or not at all"
            )
        return cls(
            base_url=url.rstrip("/"),
            token=token,
            access_client_id=client_id,
            access_client_secret=client_secret,
            poll_interval_seconds=settings.downloader_poll_interval_seconds,
            max_wait_seconds=settings.downloader_max_wait_seconds,
            max_filesize_mb=settings.downloader_max_filesize_mb,
        )


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class RemoteDownloadError(Exception):
    """Base class. ``reason`` is a short log-safe label; ``status`` the HTTP code."""

    reason = "error"

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RemoteAuthError(RemoteDownloadError):
    """401, a redirect, an HTML 403 or any other non-JSON answer."""

    reason = "auth_or_config"


class RemoteUnavailableError(RemoteDownloadError):
    """Network/DNS failure, 5xx, or the gateway reporting the origin down."""

    reason = "unavailable"


class RemoteRejectedUrlError(RemoteDownloadError):
    """400: the service refused the URL or the options."""

    reason = "rejected_url"


class RemoteQueueFullError(RemoteDownloadError):
    """429 and no budget left to retry."""

    reason = "queue_full"

    def __init__(self, message: str, *, status: int | None = None, retry_after: float) -> None:
        super().__init__(message, status=status)
        self.retry_after = retry_after


class RemoteJobFailedError(RemoteDownloadError):
    """The job ended in ``failed``. ``error_code`` comes from the service."""

    reason = "job_failed"

    def __init__(self, error_code: str | None, error: str | None) -> None:
        super().__init__(f"job failed: {error_code}")
        self.error_code = error_code
        self.error = error


class RemoteTimeoutError(RemoteDownloadError):
    """The job did not finish within ``max_wait_seconds``."""

    reason = "timeout"


class RemoteFileGoneError(RemoteDownloadError):
    """404/409 on the file endpoint, or the job expired while polling."""

    reason = "file_gone"


class RemoteUnexpectedResponseError(RemoteDownloadError):
    """A JSON answer that doesn't fit the contract."""

    reason = "unexpected_response"


class RemoteFileTooLargeError(RemoteDownloadError):
    """The file grew past the local cap while streaming."""

    reason = "too_large"


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RemoteJob:
    """The subset of the job object the bot uses."""

    job_id: str
    status: str
    filename: str | None = None
    title: str | None = None
    duration: float | None = None
    filesize: int | None = None
    ext: str | None = None
    error: str | None = None
    error_code: str | None = None

    @classmethod
    def from_json(cls, body: dict[str, Any]) -> "RemoteJob":
        job_id = body.get("job_id")
        status = body.get("status")
        if not isinstance(job_id, str) or not isinstance(status, str):
            raise RemoteUnexpectedResponseError("job object without job_id/status")
        return cls(
            job_id=job_id,
            status=status,
            filename=_opt_str(body.get("filename")),
            title=_opt_str(body.get("title")),
            duration=_opt_float(body.get("duration")),
            filesize=_opt_int(body.get("filesize")),
            ext=_opt_str(body.get("ext")),
            error=_opt_str(body.get("error")),
            error_code=_opt_str(body.get("error_code")),
        )


@dataclass(frozen=True)
class FetchedFile:
    path: Path
    size_bytes: int
    content_type: str | None
    # From Content-Disposition; the job object's filename is preferred.
    filename_hint: str | None


Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


class RemoteDownloaderClient:
    """Thin async wrapper over the job API."""

    def __init__(
        self,
        config: RemoteDownloaderConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
    ) -> None:
        self._config = config
        self._transport = transport
        self._sleep = sleep
        self._clock = clock

    @property
    def config(self) -> RemoteDownloaderConfig:
        return self._config

    # -- headers / transport ------------------------------------------------

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._config.token.get_secret_value()}",
            "Accept": "application/json",
        }
        if self._config.access_client_id and self._config.access_client_secret:
            headers["CF-Access-Client-Id"] = self._config.access_client_id.get_secret_value()
            headers["CF-Access-Client-Secret"] = (
                self._config.access_client_secret.get_secret_value()
            )
        return headers

    def _client(self, timeout: httpx.Timeout) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._config.base_url,
            headers=self._headers(),
            timeout=timeout,
            follow_redirects=False,
            transport=self._transport,
        )

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            async with self._client(_API_TIMEOUT) as client:
                return await client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise RemoteUnavailableError(f"transport error: {type(exc).__name__}") from exc

    # -- API ------------------------------------------------------------------

    async def health(self) -> bool:
        """``GET /health``. ``True`` only for a JSON ``status: ok``."""
        try:
            response = await self._request("GET", "/health")
            body = _json_or_raise(response)
        except RemoteDownloadError:
            return False
        return response.status_code == 200 and body.get("status") == "ok"

    async def submit(self, url: str) -> RemoteJob:
        """``POST /api/v1/jobs``. One 429 is the caller's to retry."""
        response = await self._request(
            "POST",
            "/api/v1/jobs",
            json={"url": url, "options": {"max_filesize_mb": self._config.max_filesize_mb}},
        )
        if response.status_code == 429:
            raise RemoteQueueFullError(
                "queue full", status=429, retry_after=_retry_after_seconds(response)
            )
        body = _json_or_raise(response)
        if response.status_code == 400:
            raise RemoteRejectedUrlError("rejected", status=400)
        if response.status_code != 202:
            raise RemoteUnexpectedResponseError(
                f"submit returned {response.status_code}", status=response.status_code
            )
        return RemoteJob.from_json(body)

    async def get_job(self, job_id: str) -> RemoteJob:
        response = await self._request("GET", f"/api/v1/jobs/{job_id}")
        body = _json_or_raise(response)
        if response.status_code == 404:
            raise RemoteFileGoneError("job expired", status=404)
        if response.status_code != 200:
            raise RemoteUnexpectedResponseError(
                f"get_job returned {response.status_code}", status=response.status_code
            )
        return RemoteJob.from_json(body)

    async def delete_job(self, job_id: str) -> None:
        """``DELETE /api/v1/jobs/{id}``. Best-effort: never raises."""
        try:
            response = await self._request("DELETE", f"/api/v1/jobs/{job_id}")
        except RemoteDownloadError as exc:
            _logger.warning(
                "remote_downloader_delete_failed",
                extra={"job_id": job_id, "reason": exc.reason},
            )
            return
        if response.status_code not in (204, 404):
            _logger.warning(
                "remote_downloader_delete_failed",
                extra={"job_id": job_id, "status": response.status_code},
            )

    async def fetch_file(self, job_id: str, dest: Path, *, max_bytes: int) -> FetchedFile:
        """Stream ``/file`` to ``dest``.

        Raises:
            RemoteFileGoneError: 404 / 409.
            RemoteFileTooLargeError: body exceeds ``max_bytes``.
            RemoteAuthError: redirect or HTML instead of the file.
        """
        try:
            async with (
                self._client(_FILE_TIMEOUT) as client,
                client.stream("GET", f"/api/v1/jobs/{job_id}/file") as response,
            ):
                if response.status_code in (404, 409):
                    raise RemoteFileGoneError("file gone", status=response.status_code)
                _check_status(response)
                if response.status_code != 200:
                    raise RemoteUnexpectedResponseError(
                        f"file returned {response.status_code}", status=response.status_code
                    )
                content_type = response.headers.get("content-type")
                if content_type and content_type.split(";")[0].strip() in (
                    "text/html",
                    "application/json",
                ):
                    raise RemoteAuthError("non-file response", status=200)
                written = 0
                with open(dest, "wb") as fp:
                    async for chunk in response.aiter_bytes(_CHUNK_SIZE):
                        written += len(chunk)
                        if written > max_bytes:
                            raise RemoteFileTooLargeError("file over cap")
                        fp.write(chunk)
                return FetchedFile(
                    path=dest,
                    size_bytes=written,
                    content_type=content_type,
                    filename_hint=_content_disposition_filename(response.headers),
                )
        except httpx.HTTPError as exc:
            raise RemoteUnavailableError(f"transport error: {type(exc).__name__}") from exc

    # -- orchestration ------------------------------------------------------

    async def submit_with_retry(self, url: str, *, deadline: float) -> RemoteJob:
        """Submit; on 429 retry once after ``Retry-After`` if the budget allows."""
        try:
            return await self.submit(url)
        except RemoteQueueFullError as exc:
            wait = exc.retry_after
            if self._clock() + wait >= deadline:
                raise
            await self._sleep(wait)
            return await self.submit(url)

    async def wait_for_completion(self, job_id: str, *, deadline: float) -> RemoteJob:
        """Poll until ``completed``; raise on ``failed`` or when ``deadline`` passes."""
        transient_failures = 0
        while True:
            try:
                job = await self.get_job(job_id)
            except RemoteUnavailableError:
                transient_failures += 1
                if transient_failures >= _MAX_POLL_TRANSIENT_FAILURES:
                    raise
            else:
                transient_failures = 0
                if job.status == "completed":
                    return job
                if job.status == "failed":
                    raise RemoteJobFailedError(job.error_code, job.error)
                if job.status not in ("queued", "downloading"):
                    raise RemoteUnexpectedResponseError(f"unknown status {job.status!r}")

            remaining = deadline - self._clock()
            if remaining <= 0:
                raise RemoteTimeoutError("job did not finish in time")
            await self._sleep(min(self._config.poll_interval_seconds, remaining))


# --------------------------------------------------------------------------- #
# Response helpers
# --------------------------------------------------------------------------- #


def _check_gateway(response: httpx.Response) -> None:
    if response.is_redirect or 300 <= response.status_code < 400:
        raise RemoteAuthError("redirect", status=response.status_code)
    if response.status_code in _GATEWAY_DOWN_STATUSES or response.status_code >= 500:
        raise RemoteUnavailableError("server error", status=response.status_code)


def _check_status(response: httpx.Response) -> None:
    _check_gateway(response)
    if response.status_code in (401, 403):
        raise RemoteAuthError("unauthorized", status=response.status_code)


def _json_or_raise(response: httpx.Response) -> dict[str, Any]:
    """Validate status class + content type, then decode the JSON object."""
    _check_status(response)
    content_type = response.headers.get("content-type", "")
    if "json" not in content_type.lower():
        raise RemoteAuthError("non-JSON response", status=response.status_code)
    try:
        body = response.json()
    except ValueError as exc:
        raise RemoteAuthError("undecodable JSON", status=response.status_code) from exc
    if not isinstance(body, dict):
        raise RemoteUnexpectedResponseError("JSON body is not an object")
    return body


_CD_FILENAME = re.compile(r"""filename\*?=(?:UTF-8'')?"?([^";]+)"?""", re.IGNORECASE)


def _content_disposition_filename(headers: httpx.Headers) -> str | None:
    raw = headers.get("content-disposition")
    if not raw:
        return None
    match = _CD_FILENAME.search(raw)
    return match.group(1).strip() if match else None


def _retry_after_seconds(response: httpx.Response) -> float:
    try:
        return max(0.0, float(response.headers.get("retry-after", "")))
    except ValueError:
        return _RETRY_AFTER_DEFAULT_SECONDS


def _opt_str(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None


def _opt_float(raw: object) -> float | None:
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw)
    return None


def _opt_int(raw: object) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return None
