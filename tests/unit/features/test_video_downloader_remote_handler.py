"""End-to-end handler tests for the remote download path (mocked API + Telegram)."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from something_really_bot.config import Settings
from something_really_bot.features.video_downloader import handler as handler_mod
from something_really_bot.features.video_downloader.handler import VideoDownloaderHandler
from something_really_bot.features.video_downloader.remote_client import (
    RemoteDownloaderClient,
    RemoteDownloaderConfig,
)
from something_really_bot.features.video_downloader.remote_flow import (
    IN_FLIGHT,
    RecentMessages,
    RemoteVideoSource,
    shutdown_in_flight,
    track,
)
from something_really_bot.routing.types import BotContext
from something_really_bot.telegram.client import TelegramSendError
from something_really_bot.telegram.models import GroupMessage, TextContent, User

BASE = "https://downloader.example.com"
JOB_ID = "00000000-0000-0000-0000-00000000000a"
ADMIN_CHAT_ID = 123456789  # fake
IG_URL = "https://www.instagram.com/reel/AbC123/"


def _ctx() -> BotContext:
    settings = Settings.model_construct(
        telegram_webhook_secret=SecretStr("x"),
        telegram_bot_token=SecretStr("tok"),
        telegram_qa_user_ids=frozenset(),
    )
    return BotContext(settings=settings, persistence=None)


def _group_message(text: str, message_id: int = 77) -> GroupMessage:
    return GroupMessage(
        update_id=message_id,
        message_id=message_id,
        chat_id=-1001,
        date=1234567890,
        content=TextContent(text=text),
        chat_title="test group",
        from_user=User(id=4242, is_bot=False, first_name="Test", last_name="User", username="tu"),
    )


@dataclass
class _FakeTelegram:
    sent_messages: list[dict[str, Any]] = field(default_factory=list)
    sent_videos: list[dict[str, Any]] = field(default_factory=list)
    edited: list[dict[str, Any]] = field(default_factory=list)
    send_video_raises: BaseException | None = None
    admin_raises: BaseException | None = None
    _next_id: int = 1000

    async def send_message(self, chat_id, text, *, reply_to_message_id=None, parse_mode=None):
        if chat_id == ADMIN_CHAT_ID and self.admin_raises is not None:
            raise self.admin_raises
        self._next_id += 1
        self.sent_messages.append(
            {"chat_id": chat_id, "text": text, "reply_to": reply_to_message_id, "id": self._next_id}
        )
        return {"message_id": self._next_id}

    async def edit_message_text(self, chat_id, message_id, text, *, parse_mode=None):
        self.edited.append({"chat_id": chat_id, "message_id": message_id, "text": text})
        return {"message_id": message_id}

    async def delete_message(self, chat_id, message_id):
        return {"ok": True}

    async def set_message_reaction(self, chat_id, message_id, emoji):
        return {"ok": True}

    async def send_video(self, chat_id, video_path, *, reply_to_message_id=None, **kwargs):
        assert Path(video_path).exists()
        if self.send_video_raises is not None:
            raise self.send_video_raises
        self.sent_videos.append(
            {
                "chat_id": chat_id,
                "path": Path(video_path),
                "name": Path(video_path).name,
                "reply_to": reply_to_message_id,
                **kwargs,
            }
        )
        return {"message_id": 555}

    def user_messages(self) -> list[str]:
        return [m["text"] for m in self.sent_messages if m["chat_id"] != ADMIN_CHAT_ID]

    def admin_messages(self) -> list[dict[str, Any]]:
        return [m for m in self.sent_messages if m["chat_id"] == ADMIN_CHAT_ID]


@dataclass
class _FakeGCS:
    uploads: list[str] = field(default_factory=list)

    async def upload(self, *, object_key, data, content_type=None):
        self.uploads.append(object_key)
        return f"gs://bucket/{object_key}"


class _Collector:
    """Scheduler that starts real tasks and lets the test await them all."""

    def __init__(self) -> None:
        self.tasks: list[asyncio.Task[Any]] = []

    def __call__(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(task)
        return task

    async def drain(self) -> None:
        while any(not t.done() for t in self.tasks):
            await asyncio.gather(*self.tasks, return_exceptions=True)


class _Api:
    """Scriptable fake of the download service."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.statuses = ["queued", "downloading", "completed"]
        self.failed_code: str | None = None
        self.submit_status = 202
        self.file_status = 200
        self.poll_delay = 0.0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "POST" and path == "/api/v1/jobs":
            if self.submit_status != 202:
                return httpx.Response(self.submit_status, json={"detail": "x"})
            return httpx.Response(202, json={"job_id": JOB_ID, "status": "queued"})
        if request.method == "DELETE":
            return httpx.Response(204)
        if path.endswith("/file"):
            if self.file_status != 200:
                return httpx.Response(self.file_status, json={"detail": "gone"})
            return httpx.Response(
                200,
                content=b"video-bytes",
                headers={"Content-Type": "video/mp4"},
            )
        if self.poll_delay:
            await asyncio.sleep(self.poll_delay)
        if self.failed_code is not None:
            return httpx.Response(
                200,
                json={
                    "job_id": JOB_ID,
                    "status": "failed",
                    "error": "x",
                    "error_code": self.failed_code,
                },
            )
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return httpx.Response(
            200,
            json={
                "job_id": JOB_ID,
                "status": status,
                "filename": "Video ../title.mp4",
                "title": "Video title",
                "duration": 12.5,
                "ext": "mp4",
            },
        )

    def deletes(self) -> int:
        return sum(1 for r in self.requests if r.method == "DELETE")


async def _noop_sleep(_s: float) -> None:
    await asyncio.sleep(0)


def _source(api: _Api, *, max_wait: float = 180.0, real_sleep: bool = False) -> RemoteVideoSource:
    config = RemoteDownloaderConfig(
        base_url=BASE,
        token=SecretStr("<secret>"),
        access_client_id=None,
        access_client_secret=None,
        poll_interval_seconds=0.01,
        max_wait_seconds=max_wait,
        max_filesize_mb=50.0,
    )
    client = RemoteDownloaderClient(
        config,
        transport=httpx.MockTransport(api),
        sleep=asyncio.sleep if real_sleep else _noop_sleep,
    )
    return RemoteVideoSource(client)


def _handler(
    *,
    telegram: _FakeTelegram,
    source: RemoteVideoSource | None,
    scheduler: _Collector,
    admin_chat_id: int | None = ADMIN_CHAT_ID,
    recent: RecentMessages | None = None,
) -> VideoDownloaderHandler:
    return VideoDownloaderHandler(
        scheduler=scheduler,
        gcs_storage_factory=_FakeGCS,
        telegram_client_factory=lambda: telegram,
        job_storage_factory=lambda: None,
        remote_source_factory=lambda: source,
        admin_chat_id_factory=lambda: admin_chat_id,
        recent_messages=recent,
    )


@pytest.fixture
def temp_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Path]:
    created: list[Path] = []
    counter = iter(range(1000))

    def fake_mkdtemp(prefix: str = "") -> str:
        path = tmp_path / f"{prefix}{next(counter)}"
        path.mkdir()
        created.append(path)
        return str(path)

    monkeypatch.setattr(handler_mod.tempfile, "mkdtemp", fake_mkdtemp)
    return created


@pytest.fixture(autouse=True)
def _no_native(monkeypatch: pytest.MonkeyPatch):
    async def forbidden(*_a, **_k):
        raise AssertionError("native yt-dlp path must not run for remote platforms")

    monkeypatch.setattr(handler_mod, "download", forbidden)


async def _run(handler: VideoDownloaderHandler, msg: GroupMessage, sched: _Collector) -> None:
    assert handler.matches(msg, _ctx())
    await handler.handle(msg, _ctx())
    await sched.drain()


# --------------------------------------------------------------------------- #


async def test_happy_path_delivers_video_and_cleans_up(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)

    await _run(handler, _group_message(f"lol {IG_URL}"), sched)

    assert len(tg.sent_videos) == 1
    video = tg.sent_videos[0]
    assert video["chat_id"] == -1001
    assert video["reply_to"] == 77
    # Only the basename of the service's filename is used.
    assert video["name"] == "title.mp4"
    assert video["duration_seconds"] == 12
    assert api.deletes() == 1
    assert all(not d.exists() for d in temp_dirs)
    submit = next(r for r in api.requests if r.method == "POST")
    assert b"instagram.com/reel/AbC123" in submit.content


async def test_disabled_feature_uses_native_path(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []

    async def fake_native(url, *, output_dir):
        called.append(url)
        raise handler_mod.VideoDownloadError("nope")

    monkeypatch.setattr(handler_mod, "download", fake_native)
    tg, sched = _FakeTelegram(), _Collector()
    handler = _handler(telegram=tg, source=None, scheduler=sched)

    await _run(handler, _group_message(IG_URL), sched)

    assert called == [IG_URL]
    assert tg.admin_messages() == []
    # /p/ posts were never handled natively and still aren't.
    assert not handler.matches(_group_message("https://www.instagram.com/p/AbC/"), _ctx())


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("unsupported", "This link isn't supported."),
        ("login_required", "That post is private or needs a login."),
        ("unavailable", "That video is unavailable."),
        ("no_video", "That post has no video."),
        ("too_large", "That video is too large to send here."),
        ("network_error", "Couldn't fetch that Instagram video right now. Try again later."),
    ],
)
async def test_failed_job_maps_error_code(temp_dirs: list[Path], code: str, expected: str) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    api.failed_code = code
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)

    await _run(handler, _group_message(IG_URL), sched)

    assert tg.sent_videos == []
    assert [e["text"] for e in tg.edited] == [expected]
    assert api.deletes() == 1
    outcome = tg.admin_messages()[-1]
    assert code in outcome["text"]


async def test_poll_timeout_deletes_job(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    api.statuses = ["queued"]
    handler = _handler(
        telegram=tg, source=_source(api, max_wait=0.05, real_sleep=True), scheduler=sched
    )

    await _run(handler, _group_message(IG_URL), sched)

    assert [e["text"] for e in tg.edited] == [
        "That video took too long to download. Try again later."
    ]
    assert api.deletes() == 1
    assert all(not d.exists() for d in temp_dirs)


@pytest.mark.parametrize("status", [404, 409])
async def test_file_gone(temp_dirs: list[Path], status: int) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    api.file_status = status
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)

    await _run(handler, _group_message(IG_URL), sched)

    assert tg.sent_videos == []
    assert len(tg.edited) == 1
    assert api.deletes() == 1
    assert all(not d.exists() for d in temp_dirs)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (429, "I'm swamped with downloads right now. Try again in a minute."),
        (401, "Couldn't fetch that Instagram video right now. Try again later."),
        (400, "Couldn't fetch that Instagram video right now. Try again later."),
    ],
)
async def test_submit_failures(temp_dirs: list[Path], status: int, expected: str) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    api.submit_status = status
    # Budget too small for a 429 retry, so the busy message goes out.
    handler = _handler(telegram=tg, source=_source(api, max_wait=5), scheduler=sched)

    await _run(handler, _group_message(IG_URL), sched)

    assert [e["text"] for e in tg.edited] == [expected]
    assert api.deletes() == 0  # no job was created


async def test_telegram_rejection_is_reported_and_cleaned_up(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    tg.send_video_raises = TelegramSendError("sendVideo HTTP 413")
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)

    await _run(handler, _group_message(IG_URL), sched)

    assert [e["text"] for e in tg.edited] == ["That video is too large to send here."]
    assert api.deletes() == 1
    assert all(not d.exists() for d in temp_dirs)


async def test_duplicate_message_starts_one_job(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)
    msg = _group_message(IG_URL)

    await handler.handle(msg, _ctx())
    await handler.handle(msg, _ctx())
    await sched.drain()

    assert sum(1 for r in api.requests if r.method == "POST") == 1
    assert len(tg.sent_videos) == 1


async def test_concurrent_jobs_run_independently(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    api.statuses = ["completed"]
    api.poll_delay = 0.05
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)

    loop = asyncio.get_running_loop()
    started = loop.time()
    for mid in (1, 2, 3):
        await handler.handle(_group_message(IG_URL, message_id=mid), _ctx())
    # handle() returns before any download finishes.
    assert tg.sent_videos == []
    await sched.drain()

    assert sorted(v["reply_to"] for v in tg.sent_videos) == [1, 2, 3]
    assert loop.time() - started < 0.15 * 3


async def test_admin_notification_contents(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)
    raw = f"{IG_URL}?igsh=abc"

    await _run(handler, _group_message(f"check {raw}"), sched)

    request_note, outcome = tg.admin_messages()
    assert IG_URL in request_note["text"]
    assert "Test User" in request_note["text"]
    assert "@tu" in request_note["text"]
    assert "4242" in request_note["text"]
    assert "test group" in request_note["text"]
    assert "-1001" in request_note["text"]
    assert outcome["reply_to"] == request_note["id"]
    assert outcome["text"].startswith("Delivered")


async def test_admin_notification_skipped_when_unset(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched, admin_chat_id=None)

    await _run(handler, _group_message(IG_URL), sched)

    assert tg.admin_messages() == []
    assert len(tg.sent_videos) == 1


async def test_admin_notification_failure_never_fails_job(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    tg.admin_raises = TelegramSendError("Forbidden: bot can't initiate conversation")
    handler = _handler(telegram=tg, source=_source(api), scheduler=sched)

    await _run(handler, _group_message(IG_URL), sched)

    assert len(tg.sent_videos) == 1


async def test_shutdown_cancels_and_deletes_remote_job(temp_dirs: list[Path]) -> None:
    api, tg, sched = _Api(), _FakeTelegram(), _Collector()
    api.statuses = ["downloading"]
    handler = _handler(
        telegram=tg, source=_source(api, real_sleep=True), scheduler=sched, admin_chat_id=None
    )

    await handler.handle(_group_message(IG_URL), _ctx())
    for _ in range(50):
        if any(r.url.path.endswith(JOB_ID) for r in api.requests):
            break
        await asyncio.sleep(0.01)
    assert IN_FLIGHT

    await shutdown_in_flight(timeout=2)

    assert api.deletes() == 1
    assert all(not d.exists() for d in temp_dirs)
    assert not IN_FLIGHT


def test_track_ignores_non_tasks() -> None:
    track(None)
    assert not IN_FLIGHT


def test_recent_messages_ttl() -> None:
    now = [0.0]
    clock: Callable[[], float] = lambda: now[0]  # noqa: E731
    recent = RecentMessages(ttl_seconds=10, clock=clock)
    assert recent.check_and_add(1, 2)
    assert not recent.check_and_add(1, 2)
    assert recent.check_and_add(1, 3)
    now[0] = 11
    assert recent.check_and_add(1, 2)
