"""URL detection for the Reels & TikToks downloader (#42).

Matches the supported short-video URL shapes from the body of a Telegram
message. Returns the first match per message; multi-URL messages aren't
supported in v1 (the feature issue lists it as an open question — start
narrow). yt-dlp itself is the source of truth for whether a URL is
actually downloadable; this regex is only the trigger gate so we don't
spin up a yt-dlp invocation for every unrelated message.
"""

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

Platform = Literal["instagram", "tiktok"]


@dataclass(frozen=True)
class DetectedVideo:
    """One supported video URL extracted from message text."""

    url: str
    platform: Platform


_INSTAGRAM_PATTERN = re.compile(
    r"https?://(?:www\.)?instagram\.com/reels?/[A-Za-z0-9_-]+/?(?:\?[^\s]*)?",
    re.IGNORECASE,
)

# TikTok has three URL shapes in the wild:
#   1. tiktok.com/@<user>/video/<id>            — full-form share
#   2. (vm|vt).tiktok.com/<short>               — share-sheet short link
#   3. tiktok.com/t/<short>                     — alternate short link
_TIKTOK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"https?://(?:www\.)?tiktok\.com/@[A-Za-z0-9_.-]+/video/\d+(?:\?[^\s]*)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"https?://(?:vm|vt)\.tiktok\.com/[A-Za-z0-9]+/?(?:\?[^\s]*)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"https?://(?:www\.)?tiktok\.com/t/[A-Za-z0-9]+/?(?:\?[^\s]*)?",
        re.IGNORECASE,
    ),
)


def detect(text: str) -> DetectedVideo | None:
    """Return the first supported video URL found in ``text``, or ``None``."""
    ig = _INSTAGRAM_PATTERN.search(text)
    if ig is not None:
        return DetectedVideo(url=ig.group(0), platform="instagram")
    for pattern in _TIKTOK_PATTERNS:
        match = pattern.search(text)
        if match is not None:
            return DetectedVideo(url=match.group(0), platform="tiktok")
    return None


# --------------------------------------------------------------------------- #
# Remote download backend routing
# --------------------------------------------------------------------------- #
#
# Used only when the remote download backend is configured. Matching is on
# the *parsed hostname*, so look-alikes (``instagram.com.evil.example``,
# ``notinstagram.com``) and platform names that only appear in the path or
# query never match. The remote service follows redirects and short links
# itself, so the URL is passed on as-is apart from light normalization.

_REMOTE_HOSTS: dict[str, Platform] = {
    "instagram.com": "instagram",
    "www.instagram.com": "instagram",
    "m.instagram.com": "instagram",
    "instagr.am": "instagram",
    "tiktok.com": "tiktok",
    "www.tiktok.com": "tiktok",
    "m.tiktok.com": "tiktok",
    "vm.tiktok.com": "tiktok",
    "vt.tiktok.com": "tiktok",
}

# Hosts whose every path is a share/short link.
_SHORT_LINK_HOSTS = frozenset({"vm.tiktok.com", "vt.tiktok.com", "instagr.am"})

_INSTAGRAM_PATH = re.compile(r"^/(?:[A-Za-z0-9_.]+/)?(?:p|reels?|tv|share)/[^/]+", re.IGNORECASE)
_TIKTOK_PATH = re.compile(r"^/(?:@[^/]+/video/\d+|t/[^/]+)", re.IGNORECASE)

_URL_CANDIDATE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
# Trailing characters that are almost always sentence/markdown punctuation.
_TRAILING_JUNK = ".,;:!?)]}>*_~`'\""
_TRACKING_PARAMS = frozenset({"igsh", "igshid"})


def detect_remote(text: str) -> DetectedVideo | None:
    """Return the first Instagram/TikTok video URL in ``text``, by hostname."""
    for match in _URL_CANDIDATE.finditer(text):
        url = _normalize_url(match.group(0))
        platform = remote_platform_for(url)
        if platform is not None:
            return DetectedVideo(url=url, platform=platform)
    return None


def remote_platform_for(url: str) -> Platform | None:
    """Platform for ``url`` when it is a supported video/share link, else ``None``."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or parts.username or parts.password:
        return None
    platform = _REMOTE_HOSTS.get(host)
    if platform is None:
        return None
    path = parts.path or "/"
    if host in _SHORT_LINK_HOSTS:
        return platform if path.strip("/") else None
    pattern = _INSTAGRAM_PATH if platform == "instagram" else _TIKTOK_PATH
    return platform if pattern.match(path) else None


def _normalize_url(raw: str) -> str:
    url = raw.strip()
    # Markdown link tail: ``[text](https://…)`` leaves a trailing ``)``.
    while url and url[-1] in _TRAILING_JUNK:
        url = url[:-1]
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    kept = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS and not key.lower().startswith("utm_")
    ]
    return urlunsplit(parts._replace(query=urlencode(kept)))


def redact_url(url: str) -> str:
    """Scheme, host and path only — safe for INFO+ logs."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable>"
    return urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))
