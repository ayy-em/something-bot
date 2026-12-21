"""Hostname-based routing for the optional remote download backend."""

import pytest

from something_really_bot.features.video_downloader.detector import (
    detect,
    detect_remote,
    redact_url,
    remote_platform_for,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/p/AbC123/",
        "https://instagram.com/reel/AbC123/",
        "https://www.instagram.com/reels/AbC123/",
        "https://m.instagram.com/tv/AbC123",
        "https://www.instagram.com/share/reel/AbC123/",
        "https://www.instagram.com/share/AbC123",
        "https://www.instagram.com/someone/reel/AbC123/",
        "https://instagr.am/p/AbC123/",
        "HTTPS://WWW.INSTAGRAM.COM/reel/AbC123/",
    ],
)
def test_instagram_urls_route_remote(url: str) -> None:
    assert remote_platform_for(url) == "instagram"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.tiktok.com/@some.user/video/1234567890",
        "https://tiktok.com/@u/video/1",
        "https://m.tiktok.com/@u/video/1?lang=en",
        "https://vm.tiktok.com/ZMabc123/",
        "https://vt.tiktok.com/ZSabc123/",
        "https://www.tiktok.com/t/ZTabc123/",
    ],
)
def test_tiktok_urls_route_remote(url: str) -> None:
    assert remote_platform_for(url) == "tiktok"


@pytest.mark.parametrize(
    "url",
    [
        "https://instagram.com.evil.example/reel/AbC123/",
        "https://notinstagram.com/reel/AbC123/",
        "https://evil.example/instagram.com/reel/AbC123/",
        "https://evil.example/?u=https://www.instagram.com/reel/AbC123/",
        "https://tiktok.com.evil.example/@u/video/1",
        "https://faketiktok.com/@u/video/1",
        "https://www.instagram.com/someone/",
        "https://www.tiktok.com/@someone",
        "https://www.tiktok.com/discover",
        "https://vm.tiktok.com/",
        "https://user:pass@www.instagram.com/reel/AbC123/",
        "ftp://www.instagram.com/reel/AbC123/",
        "https://www.youtube.com/watch?v=abc",
    ],
)
def test_lookalikes_and_non_video_urls_do_not_route(url: str) -> None:
    assert remote_platform_for(url) is None
    assert detect_remote(f"look {url}") is None


def test_detect_remote_trims_markdown_and_punctuation() -> None:
    video = detect_remote("lol [this](https://www.instagram.com/reel/AbC123/).")
    assert video is not None
    assert video.url == "https://www.instagram.com/reel/AbC123/"
    assert video.platform == "instagram"


def test_detect_remote_strips_tracking_params_only() -> None:
    video = detect_remote(
        "https://www.instagram.com/reel/AbC123/?igsh=xyz&utm_source=ig&keep=1 nice"
    )
    assert video is not None
    assert video.url == "https://www.instagram.com/reel/AbC123/?keep=1"


def test_detect_remote_keeps_short_link_as_is() -> None:
    video = detect_remote("https://vm.tiktok.com/ZMabc123/")
    assert video is not None
    assert video.url == "https://vm.tiktok.com/ZMabc123/"
    assert video.platform == "tiktok"


def test_detect_remote_skips_lookalike_then_finds_real_link() -> None:
    video = detect_remote(
        "https://instagram.com.evil.example/reel/x https://www.tiktok.com/@u/video/9"
    )
    assert video is not None
    assert video.platform == "tiktok"


def test_other_urls_still_use_native_detector() -> None:
    # The legacy detector is untouched and still serves the disabled case.
    assert detect("https://www.instagram.com/reel/AbC123/") is not None
    assert detect("https://www.youtube.com/watch?v=abc") is None


def test_redact_url_drops_query_and_credentials() -> None:
    assert (
        redact_url("https://user:pw@www.instagram.com/reel/AbC/?igsh=secret")
        == "https://www.instagram.com/reel/AbC/"
    )
