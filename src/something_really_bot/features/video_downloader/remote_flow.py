"""Glue between the video downloader handler and the remote download client.

* :class:`RemoteVideoSource` — submit → poll → stream file → delete,
  returning the same :class:`DownloadedVideo` the yt-dlp path returns so
  the existing GCS + Telegram delivery code is reused unchanged.
* :func:`remote_user_message` — one short user-facing message per failure.
* :class:`RecentMessages` — in-memory TTL dedup on ``(chat_id, message_id)``.
* :class:`AdminNotifier` — optional fire-and-forget request/outcome notes.
* :data:`IN_FLIGHT` / :func:`shutdown_in_flight` — cancel jobs on shutdown.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from something_really_bot.features.video_downloader.detector import DetectedVideo, redact_url
from something_really_bot.features.video_downloader.downloader import (
    MAX_FILE_SIZE_BYTES,
    DownloadedVideo,
)
from something_really_bot.features.video_downloader.remote_client import (
    RemoteDownloaderClient,
    RemoteDownloadError,
    RemoteFileTooLargeError,
    RemoteJobFailedError,
    RemoteQueueFullError,
    RemoteTimeoutError,
)
from something_really_bot.logging import get_logger
from something_really_bot.telegram.client import TelegramClient, TelegramSendError

_logger = get_logger(__name__)

# Instagram/TikTok never fall back to the built-in yt-dlp path when the
# remote service fails: that would hide the outage and bring back the
# original reliability problem. Kept as a single switch for later; off.
REMOTE_FALLBACK_TO_NATIVE = False


# --------------------------------------------------------------------------- #
# User-facing messages
# --------------------------------------------------------------------------- #

_JOB_FAILED_MESSAGES: dict[str, str] = {
    "unsupported": "This link isn't supported.",
    "login_required": "That post is private or needs a login.",
    "unavailable": "That video is unavailable.",
    "no_video": "That post has no video.",
    "too_large": "That video is too large to send here.",
}
MESSAGE_TOO_LARGE = _JOB_FAILED_MESSAGES["too_large"]
MESSAGE_BUSY = "I'm swamped with downloads right now. Try again in a minute."
MESSAGE_TIMEOUT = "That video took too long to download. Try again later."
MESSAGE_GENERIC = "Couldn't fetch that {platform} video right now. Try again later."
MESSAGE_TELEGRAM_REJECTED = "Telegram wouldn't accept that video file. Logged for review."


def remote_user_message(exc: RemoteDownloadError, platform_label: str) -> str:
    if isinstance(exc, RemoteJobFailedError):
        return _JOB_FAILED_MESSAGES.get(
            exc.error_code or "", MESSAGE_GENERIC.format(platform=platform_label)
        )
    if isinstance(exc, RemoteFileTooLargeError):
        return MESSAGE_TOO_LARGE
    if isinstance(exc, RemoteQueueFullError):
        return MESSAGE_BUSY
    if isinstance(exc, RemoteTimeoutError):
        return MESSAGE_TIMEOUT
    return MESSAGE_GENERIC.format(platform=platform_label)


def telegram_rejection_message(exc: TelegramSendError) -> str:
    text = str(exc).lower()
    if "too large" in text or "413" in text:
        return MESSAGE_TOO_LARGE
    return MESSAGE_TELEGRAM_REJECTED


def outcome_code(exc: BaseException) -> str:
    """Short label for logs and the admin note."""
    if isinstance(exc, RemoteJobFailedError):
        return exc.error_code or "job_failed"
    if isinstance(exc, RemoteDownloadError):
        return exc.reason
    return type(exc).__name__


# --------------------------------------------------------------------------- #
# Remote source
# --------------------------------------------------------------------------- #

_SAFE_FILENAME = re.compile(r"[^A-Za-z0-9._ -]+")


def safe_filename(raw: str | None, *, fallback: str) -> str:
    """Basename-only, conservative charset, bounded length, keeps the extension."""
    if not raw:
        return fallback
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = _SAFE_FILENAME.sub("_", name).strip(" .")
    if not name:
        return fallback
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        name = f"{stem[: 95 - len(ext)]}.{ext}" if dot and len(ext) <= 5 else name[:100]
    return name


class RemoteVideoSource:
    """Downloads one video through :class:`RemoteDownloaderClient`."""

    def __init__(
        self,
        client: RemoteDownloaderClient,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._clock = clock

    async def download(self, video: DetectedVideo, *, output_dir: Path) -> DownloadedVideo:
        """Run the job to completion and stream the file into ``output_dir``.

        The remote job is always deleted before returning: after the file is
        fetched, after a failure, on timeout (which cancels the server-side
        download) and on task cancellation.

        Raises:
            RemoteDownloadError: any failure, typed by cause.
        """
        started = self._clock()
        deadline = started + self._client.config.max_wait_seconds
        job_id: str | None = None
        outcome = "ok"
        status: int | None = None
        try:
            job = await self._client.submit_with_retry(video.url, deadline=deadline)
            job_id = job.job_id
            job = await self._client.wait_for_completion(job_id, deadline=deadline)

            output_dir.mkdir(parents=True, exist_ok=True)
            partial = output_dir / "remote.part"
            fetched = await self._client.fetch_file(job_id, partial, max_bytes=MAX_FILE_SIZE_BYTES)
            ext = (job.ext or "mp4").lstrip(".")
            name = safe_filename(job.filename or fetched.filename_hint, fallback=f"video.{ext}")
            path = partial.rename(output_dir / name)
            return DownloadedVideo(
                path=path,
                size_bytes=fetched.size_bytes,
                duration_seconds=job.duration,
                width=None,
                height=None,
                ext=path.suffix.lstrip(".") or ext,
                title=job.title,
            )
        except RemoteDownloadError as exc:
            outcome = outcome_code(exc)
            status = exc.status
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            if job_id is not None:
                # Also runs after a cancellation (shutdown): the
                # CancelledError has already been delivered, so this await
                # completes unless the task is cancelled a second time.
                await self._client.delete_job(job_id)
            log = _logger.info if outcome == "ok" else _logger.warning
            log(
                "remote_download_finished",
                extra={
                    "platform": video.platform,
                    "url": redact_url(video.url),
                    "job_id": job_id,
                    "outcome": outcome,
                    "http_status": status,
                    "duration_ms": int((self._clock() - started) * 1000),
                },
            )


# --------------------------------------------------------------------------- #
# Dedup
# --------------------------------------------------------------------------- #


class RecentMessages:
    """Small in-memory TTL set of ``(chat_id, message_id)`` pairs."""

    def __init__(
        self, ttl_seconds: float = 3600.0, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._seen: dict[tuple[int, int], float] = {}

    def check_and_add(self, chat_id: int, message_id: int) -> bool:
        """``True`` the first time a key is seen within the TTL, else ``False``."""
        now = self._clock()
        self._seen = {k: t for k, t in self._seen.items() if now - t < self._ttl}
        key = (chat_id, message_id)
        if key in self._seen:
            return False
        self._seen[key] = now
        return True


# --------------------------------------------------------------------------- #
# Admin notifications
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RequestInfo:
    url: str
    platform: str
    user_id: int
    user_display_name: str
    username: str | None
    chat_id: int
    chat_title: str | None


Scheduler = Callable[[Coroutine[Any, Any, Any]], Any]


class AdminNotifier:
    """Sends a note per request, and a reply with the outcome. Never raises."""

    def __init__(self, telegram: TelegramClient, chat_id: int, schedule: Scheduler) -> None:
        self._telegram = telegram
        self._chat_id = chat_id
        self._schedule = schedule

    def request_received(self, info: RequestInfo) -> "Awaitable[int | None]":
        """Fire-and-forget the request note; await the result for its message id."""
        future: asyncio.Future[int | None] = asyncio.get_running_loop().create_future()

        async def _send() -> None:
            message_id = await self._send(_format_request(info))
            if not future.done():
                future.set_result(message_id)

        self._schedule(_send())
        return future

    async def outcome(self, request_note: "Awaitable[int | None]", text: str) -> None:
        try:
            reply_to = await asyncio.wait_for(request_note, timeout=15)
        except Exception:  # noqa: BLE001 — never let the note affect the job
            reply_to = None
        await self._send(text, reply_to=reply_to)

    async def _send(self, text: str, *, reply_to: int | None = None) -> int | None:
        try:
            result = await self._telegram.send_message(
                chat_id=self._chat_id, text=text, reply_to_message_id=reply_to
            )
        except Exception as exc:  # noqa: BLE001
            _logger.warning("admin_notify_failed", extra={"exception_type": type(exc).__name__})
            return None
        raw = result.get("message_id") if isinstance(result, dict) else None
        return raw if isinstance(raw, int) else None


def _format_request(info: RequestInfo) -> str:
    username = f"@{info.username}" if info.username else "(no username)"
    chat = info.chat_title or "private chat"
    return (
        f"Download request ({info.platform})\n"
        f"{info.url}\n"
        f"From: {info.user_display_name} {username} [{info.user_id}]\n"
        f"Chat: {chat} [{info.chat_id}]"
    )


# --------------------------------------------------------------------------- #
# In-flight tracking / shutdown
# --------------------------------------------------------------------------- #

IN_FLIGHT: set[asyncio.Task[Any]] = set()


def track(task: Any) -> None:
    if isinstance(task, asyncio.Task):
        IN_FLIGHT.add(task)
        task.add_done_callback(IN_FLIGHT.discard)


async def shutdown_in_flight(timeout: float = 8.0) -> None:
    """Cancel in-flight remote jobs; their ``finally`` blocks delete remote
    jobs and temp dirs. Waits at most ``timeout`` seconds."""
    tasks = [t for t in IN_FLIGHT if not t.done()]
    if not tasks:
        return
    _logger.warning("remote_download_shutdown_cancelling", extra={"count": len(tasks)})
    for task in tasks:
        task.cancel()
    await asyncio.wait(tasks, timeout=timeout)
