"""Official promotional pictures: the thumbnail of the publisher's own trailer for the game.

Most announcement stories embed the publisher's trailer from YouTube. A picture is taken only when
all of this holds (docs/IMAGES.md, "Official trailer images"):

* the video is embedded or linked on one of the story's own source pages (``gather`` records the
  video ids it finds in each page);
* YouTube's oEmbed record names a channel that belongs to a known organization in
  ``data/orgs.json`` (Nintendo, Level-5, Embark Studios, ...) and is not a news outlet from the
  source list ("Nintendo Life" is an outlet, "Nintendo of America" is the publisher);
* the video's title names the game from the headline, every word of it, in order;
* the full-size thumbnail exists and passes the normal picture checks (at least 800 px wide).

The picture is credited to the channel, with the license ``Official promotional image`` and a link to
the video, so every credit names where the picture really came from. Pictures from news sites are never
used. Nothing here may stop a story from publishing: any doubt or error means no picture.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

import commons as commons_stage
import images as images_stage

logger = logging.getLogger("gamersxpress.pipeline.official")

LICENSE = "Official promotional image"
USER_AGENT = "GamersXpress/0.1 (+https://gamersxpress.com; news-pipeline)"
TIMEOUT_SECONDS = 15
MAX_FETCH_BYTES = 8_000_000
#: At most this many videos are checked per story (each costs one oEmbed call).
MAX_VIDEOS = 8
OEMBED_URL = "https://www.youtube.com/oembed?format=json&url="
WATCH_URL = "https://www.youtube.com/watch?v={id}"
#: The full-size thumbnail (1280x720). The smaller ones are under the 800 px minimum.
THUMBNAIL_URL = "https://i.ytimg.com/vi/{id}/maxresdefault.jpg"
#: YouTube Data API search, used only when the source pages give no usable trailer (owner-requested, 2026-12-18).
SEARCH_URL = "https://www.googleapis.com/youtube/v3/search?"
#: The environment variable holding the YouTube Data API key; without it the search is skipped.
API_KEY_ENV = "YOUTUBE_API_KEY"
#: Each search costs 100 of the free 10,000 daily quota units, so at most this many per story.
MAX_SEARCHES = 2
#: Results asked for per search.
SEARCH_RESULTS = 5
_ALLOWED_PREFIXES = ("https://www.youtube.com/oembed?", "https://i.ytimg.com/vi/", SEARCH_URL)

#: A YouTube video id in a page: an embed, a watch link, a short link or a Shorts link.
YOUTUBE_ID_RE = re.compile(
    r"(?:youtube(?:-nocookie)?\.com/(?:embed/|watch\?(?:[^\"'\s<>]*?&(?:amp;)?)?v=|shorts/|v/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"
)

Fetch = Callable[[str], tuple[int, str, bytes]]


class OfficialError(Exception):
    """A network or format problem while looking up an official picture."""


def youtube_ids(html: object, limit: int = MAX_VIDEOS) -> list[str]:
    """The YouTube video ids a page embeds or links to, in page order, without repeats."""
    found: list[str] = []
    for match in YOUTUBE_ID_RE.finditer(str(html or "")):
        video = match.group(1)
        if video not in found:
            found.append(video)
            if len(found) >= limit:
                break
    return found


def allowed_url(url: object) -> bool:
    return isinstance(url, str) and url.startswith(_ALLOWED_PREFIXES)


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # noqa: D401 - urllib hook
        return None


def default_fetch(url: str, *, timeout: int = TIMEOUT_SECONDS) -> tuple[int, str, bytes]:
    """GET ``url`` (YouTube oEmbed and thumbnail hosts only) and return ``(status, content type, body)``."""
    if not allowed_url(url):
        raise OfficialError(f"refusing to fetch {redact(url)!r}: not a YouTube oEmbed, thumbnail or search link")
    opener = urllib.request.build_opener(_NoRedirects())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_FETCH_BYTES + 1)
            if len(body) > MAX_FETCH_BYTES:
                raise OfficialError(f"{redact(url)} is larger than {MAX_FETCH_BYTES} bytes")
            return response.status, response.headers.get("Content-Type", ""), body
    except urllib.error.HTTPError as error:
        return error.code, "", b""
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise OfficialError(f"could not reach YouTube: {error}") from error


def redact(url: object) -> str:
    """``url`` with any API key hidden, for messages and logs."""
    return re.sub(r"([?&]key=)[^&]*", r"\1***", str(url))


def search_videos(phrase: str, fetch: Fetch, key: str, limit: int = SEARCH_RESULTS) -> list[str]:
    """The ids of YouTube's top videos for "<phrase> trailer", most relevant first; [] when the search fails."""
    query = urllib.parse.urlencode(
        {"part": "id", "type": "video", "maxResults": limit, "q": f"{phrase} trailer", "key": key}
    )
    status, _type, body = fetch(SEARCH_URL + query)
    if status != 200:
        raise OfficialError(f"YouTube search for {phrase!r} answered {status}")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise OfficialError("YouTube search did not return JSON") from error
    ids: list[str] = []
    for item in (data.get("items") if isinstance(data, dict) else None) or []:
        video = ((item or {}).get("id") or {}).get("videoId") if isinstance(item, dict) else None
        if isinstance(video, str) and re.fullmatch(r"[A-Za-z0-9_-]{11}", video) and video not in ids:
            ids.append(video)
    return ids


def normalize(text: object) -> list[str]:
    return commons_stage.normalize(text)


def _contains(haystack: list[str], needle: list[str]) -> bool:
    return bool(needle) and any(haystack[i : i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1))


def load_official_names(path: str | Path | None = None) -> list[list[str]]:
    """Normalized names (canonical and aliases) of the known organizations in ``data/orgs.json``."""
    path = Path(path) if path else Path(__file__).resolve().parent.parent / "data" / "orgs.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names: list[list[str]] = []
    for entry in data.get("organizations") or []:
        values = [entry] if isinstance(entry, str) else [entry.get("canonical"), *(entry.get("aliases") or [])]
        for value in values:
            tokens = normalize(value)
            if tokens and tokens not in names:
                names.append(tokens)
    return names


def is_official_channel(author: object, official: list[list[str]], outlets: Iterable[object]) -> bool:
    """A channel named after a known organization, and not after a news outlet from the source list."""
    tokens = normalize(author)
    if not tokens:
        return False
    for outlet in outlets:
        outlet_tokens = normalize(outlet)
        if outlet_tokens and (outlet_tokens == tokens or _contains(tokens, outlet_tokens)):
            return False
    return any(_contains(tokens, name) for name in official)


def names_game(video_title: object, phrase: str) -> bool:
    """The video's title names every word of the game, in order."""
    return _contains(normalize(video_title), normalize(phrase))


def oembed(video: str, fetch: Fetch) -> dict | None:
    url = OEMBED_URL + urllib.parse.quote(WATCH_URL.format(id=video), safe="")
    status, _type, body = fetch(url)
    if status != 200:
        return None
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def find_hero(
    *,
    title: str,
    entities: list[str] | None,
    slug: str,
    public_dir: str | Path,
    videos: Iterable[str] | None,
    outlets: Iterable[object] = (),
    fetch: Fetch | None = None,
    official: list[list[str]] | None = None,
    image_settings: dict | None = None,
    trace: Callable[[str], None] | None = None,
) -> dict | None:
    """The thumbnail of the publisher's own trailer for the headline's game, or None."""
    say = images_stage.guarded_trace(trace or logger.info, logger)
    fetch = fetch or default_fetch
    ids = [video for video in dict.fromkeys(videos or []) if re.fullmatch(r"[A-Za-z0-9_-]{11}", str(video))][:MAX_VIDEOS]
    if not ids:
        return None
    phrases = commons_stage.product_phrases(title, entities, 3)
    if not phrases:
        say(f"official: no game name in the headline {title!r}")
        return None
    official = official if official is not None else load_official_names()
    outlets = [outlet for outlet in outlets if outlet]
    try:
        for video in ids:
            data = oembed(video, fetch)
            if not data:
                say(f"official: video {video} has no oEmbed record")
                continue
            author, video_title = str(data.get("author_name") or ""), str(data.get("title") or "")
            if not is_official_channel(author, official, outlets):
                say(f"official: video {video} is from {author!r}, not a known publisher")
                continue
            phrase = next((item for item in phrases if names_game(video_title, item)), None)
            if phrase is None:
                say(f"official: video {video} ({video_title!r}) does not name {phrases}")
                continue
            status, content_type, body = fetch(THUMBNAIL_URL.format(id=video))
            if status != 200 or not content_type.lower().startswith("image/"):
                say(f"official: video {video} has no full-size thumbnail ({status})")
                continue
            destination = Path(public_dir) / "images" / f"{slug}.webp"
            try:
                info = images_stage.process_image(body, destination, settings=image_settings)
            except images_stage.ImageError as error:
                say(f"official: the thumbnail of {video} is unusable: {error}")
                continue
            hero = {
                "src": f"/images/{slug}.webp",
                "alt": f"Official trailer image for {phrase} from {author}",
                "credit": author,
                "license": LICENSE,
                "title": video_title[: images_stage.MAX_TITLE_CHARS],
                "sourceUrl": WATCH_URL.format(id=video),
                "width": info["width"],
                "height": info["height"],
            }
            say(f"official: {author} trailer {video} ({video_title!r}) -> {destination}")
            return {"hero": hero, "path": destination, "video": video}
    except OfficialError as error:
        images_stage.guarded_trace(trace or logger.warning, logger)(f"official: {error}")
    except Exception:  # a picture must never stop a story from publishing
        logger.exception("official: unexpected error")
    return None


def search_hero(
    *,
    title: str,
    entities: list[str] | None,
    slug: str,
    public_dir: str | Path,
    outlets: Iterable[object] = (),
    fetch: Fetch | None = None,
    key: str | None = None,
    official: list[list[str]] | None = None,
    image_settings: dict | None = None,
    trace: Callable[[str], None] | None = None,
) -> dict | None:
    """The publisher's own trailer thumbnail, found by searching YouTube when the sources embed none, or None.

    The search only finds candidates: each video must still pass every check of ``find_hero`` (a known
    publisher's channel, a title naming the game, a full-size thumbnail). Skipped without an API key.
    """
    say = images_stage.guarded_trace(trace or logger.info, logger)
    key = key if key is not None else os.environ.get(API_KEY_ENV, "").strip()
    if not key:
        say(f"official: no {API_KEY_ENV}, so no YouTube search")
        return None
    fetch = fetch or default_fetch
    phrases = commons_stage.product_phrases(title, entities, MAX_SEARCHES)
    if not phrases:
        say(f"official: no game name in the headline {title!r} to search for")
        return None
    try:
        for phrase in phrases[:MAX_SEARCHES]:
            videos = search_videos(phrase, fetch, key)
            say(f"official: YouTube search for {phrase!r} trailer: {len(videos)} video(s)")
            if not videos:
                continue
            hero = find_hero(
                title=title, entities=entities, slug=slug, public_dir=public_dir, videos=videos, outlets=outlets,
                fetch=fetch, official=official, image_settings=image_settings, trace=trace,
            )
            if hero is not None:
                return hero
    except OfficialError as error:
        images_stage.guarded_trace(trace or logger.warning, logger)(f"official: {error}")
    except Exception:  # a picture must never stop a story from publishing
        logger.exception("official: unexpected error in the YouTube search")
    return None


__all__ = ["LICENSE", "find_hero", "search_hero", "youtube_ids", "is_official_channel", "names_game"]
