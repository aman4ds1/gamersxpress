"""Automatic Steam store images for PC game stories (images stage 2).

When a story is about a game that has a Steam page, its key art is fetched from Valve's public
store data, resized into our own ``public/images/<slug>.webp`` and attached to the article as its
``hero`` (credit: the developer; license: ``Steam store``; link: the store page). The picture is
Valve's CDN copy of the developer's own promotional art, used to illustrate coverage of that game.
It is not a formal license, so this stage has a switch: ``images.steam.enabled`` in config.yaml.

The match is deliberately strict. A Steam app is used only when

* its name appears in the story's headline as a whole phrase (so "Path of Exile 2" matches the
  app of that name, and a headline that merely contains an everyday word does not);
* it is a game, not DLC, a demo, a soundtrack or a bundle; and
* it carries no adult-only sexual content descriptor.

A one-word game name must also be a proper name the headline stands on, not an ordinary word.

Anything that goes wrong (no match, no usable picture, a network error) yields no hero and never
stops a story from publishing: the article simply has no picture on the page.

All network access goes through one function, ``fetch(url) -> (status, content_type, body)``. The
default one refuses anything but https, any host outside Steam's, redirects, and bodies over 8 MB;
tests replace it.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import sys

import yaml

# Run as ``python -m pipeline.steam``, the sibling modules are not importable yet.
_PIPELINE_DIR = Path(__file__).resolve().parent
if str(_PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(_PIPELINE_DIR))

import cluster  # noqa: E402
import images as images_stage  # noqa: E402

logger = logging.getLogger("gamersxpress.pipeline.steam")

CONFIG_PATH = Path(__file__).resolve().parent / "config.yaml"
STORE_HOST = "store.steampowered.com"
ASSET_HOST_SUFFIX = ".steamstatic.com"
SEARCH_URL = "https://store.steampowered.com/api/storesearch/?term={term}&l=english&cc=US"
DETAILS_URL = "https://store.steampowered.com/api/appdetails?appids={app_id}&l=english"
STORE_PAGE_URL = "https://store.steampowered.com/app/{app_id}/"
LIBRARY_HERO_URL = "https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/library_hero.jpg"
USER_AGENT = "GamersXpress/1.0 (+https://gamersxpress.com)"
MAX_FETCH_BYTES = 8_000_000
#: Steam content descriptors for adult-only and frequent sexual content: no picture for these.
ADULT_DESCRIPTORS = frozenset({3, 4})
#: How many screenshots to try after the wide library art.
MAX_SCREENSHOTS = 3

DEFAULTS: dict[str, Any] = {"enabled": True, "max_queries": 3, "timeout_seconds": 10}

Fetch = Callable[[str], "tuple[int, str, bytes]"]


class SteamError(RuntimeError):
    """A network or format problem talking to Steam."""


def load_steam_config(path: str | Path | None = None) -> dict[str, Any]:
    """The ``images.steam`` settings from config.yaml over the defaults."""
    settings = dict(DEFAULTS)
    try:
        data = yaml.safe_load(Path(path or CONFIG_PATH).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        data = {}
    section = ((data.get("images") or {}).get("steam")) if isinstance(data, dict) else None
    if isinstance(section, dict):
        if isinstance(section.get("enabled"), bool):
            settings["enabled"] = section["enabled"]
        for key in ("max_queries", "timeout_seconds"):
            value = section.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                settings[key] = value
    return settings


def allowed_url(url: object) -> bool:
    """Whether ``url`` is an https link to Steam's store or one of its asset servers."""
    try:
        parts = urllib.parse.urlsplit(str(url))
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and (host == STORE_HOST or host.endswith(ASSET_HOST_SUFFIX)) and not parts.username


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # a redirect could leave Steam's hosts
        return None


def default_fetch(url: str, *, timeout: int = DEFAULTS["timeout_seconds"]) -> tuple[int, str, bytes]:
    """GET ``url`` (Steam hosts only) and return ``(status, content type, body)``."""
    if not allowed_url(url):
        raise SteamError(f"refusing to fetch {url!r}: not an https Steam link")
    opener = urllib.request.build_opener(_NoRedirects())
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json,image/*"})
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_FETCH_BYTES + 1)
            if len(body) > MAX_FETCH_BYTES:
                raise SteamError(f"{url} is larger than {MAX_FETCH_BYTES} bytes")
            return response.status, response.headers.get("Content-Type", ""), body
    except urllib.error.HTTPError as error:
        return error.code, "", b""
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise SteamError(f"could not reach Steam: {error}") from error


# --- matching ------------------------------------------------------------------------------------


def normalize(text: object) -> list[str]:
    """Lowercase word tokens: accents folded, trademark signs and apostrophes dropped."""
    # Trademark signs go first: folding accents would turn "™" into the letters "tm".
    cleaned = re.sub(r"[™®©℠'’‘`]", "", str(text or ""))
    return re.findall(r"[a-z0-9]+", cluster.strip_diacritics(cleaned).lower())


def _contains(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    return any(haystack[i : i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1))


def proper_names(title: str, entities: list[str] | None) -> list[list[str]]:
    """The normalized proper-name phrases a headline stands on: its phrases and listed entities."""
    names = [normalize(phrase) for phrase in cluster.story_phrases(title)]
    title_tokens = normalize(title)
    names += [normalize(entity) for entity in entities or [] if _contains(title_tokens, normalize(entity))]
    return [name for name in names if name]


#: Words that are never a game's name on their own. "Methodical Games" once became the three terms "Activision",
#: "Methodical" and "Games", which used up every search and left "Halo" unsearched.
GENERIC_TERMS = frozenset({"game", "games", "studio", "studios", "entertainment", "interactive", "the"})
#: A word after a name in the headline that says the story is about a game in that series ("the next Halo game").
#: "games" is left out: "Epic Games" or "Riot Games" is a company, not a series.
SERIES_CUES = frozenset({"game", "series", "franchise", "sequel", "entry", "remake", "remaster",
                         "movie", "film"})


#: How many of a series search's results are opened to see who makes them.
MAX_SERIES_LOOKUPS = 5


def series_names(title: str, terms: list[str]) -> list[str]:
    """The terms the headline uses as a series name: followed by "game", "series", "sequel" and the like."""
    title_tokens = normalize(title)
    found: list[str] = []
    for term in terms:
        needle = normalize(term)
        for i in range(len(title_tokens) - len(needle)):
            if title_tokens[i : i + len(needle)] == needle and title_tokens[i + len(needle)] in SERIES_CUES:
                found.append(term)
                break
    return found


def search_terms(title: str, entities: list[str] | None, limit: int) -> list[str]:
    """What to search Steam for: series names first, then the headline's other proper-name phrases, longest first."""
    seen: set[str] = set()
    terms: list[str] = []
    candidates = list(cluster.story_phrases(title)) + [e for e in entities or [] if _contains(normalize(title), normalize(e))]
    for phrase in sorted(candidates, key=lambda item: -len(item)):
        key = " ".join(normalize(phrase))
        if key and key not in seen and key not in GENERIC_TERMS:
            seen.add(key)
            terms.append(phrase)
    series = series_names(title, terms)
    terms = series + [term for term in terms if term not in series]
    return images_stage.with_base_games(terms)[:limit]


def sequel_stem(term: str) -> str | None:
    """The series name of a numbered sequel ("Wolfenstein 3" -> "Wolfenstein"), or None when ``term`` has no number."""
    words = str(term or "").split()
    if len(words) >= 2 and (words[-1].isdigit() or words[-1].lower() in images_stage.ROMAN_NUMERALS):
        return " ".join(words[:-1])
    return None


def series_match(items: list[dict], series: str) -> dict | None:
    """For a headline about a series rather than one game ("the next Halo game"): Steam's most relevant game
    whose name starts with the series name ("Halo: The Master Chief Collection"). Steam lists by relevance."""
    needle = normalize(series)
    for item in items:
        tokens = normalize(item.get("name"))
        if needle and len(tokens) > len(needle) and tokens[: len(needle)] == needle:
            return item
    return None


def series_match_by_company(items: list[dict], series: str, names: list[list[str]], fetch: Fetch) -> dict | None:
    """The first game with the series word in its name that is made or published by a company the story names.

    "Pearl Abyss is developing a new Desert series MMO" is about Crimson Desert, not "Desert Stalker", an
    unrelated game Steam also lists for "Desert" (2026-12-27).
    """
    needle = normalize(series)
    companies = [name for name in names if name != needle]
    for item in [item for item in items if _contains(normalize(item.get("name")), needle)][:MAX_SERIES_LOOKUPS]:
        try:
            details = game_details(item["id"], fetch)
        except SteamError:
            continue
        makers = [normalize(maker) for key in ("developers", "publishers") for maker in (details or {}).get(key) or []]
        if any(_contains(maker, company) for maker in makers for company in companies):
            return item
    return None


#: Sequel numbers a store may write in Roman and a headline in digits. "X" stays a letter: "Mega Man X" is not "Mega Man 10".
_SEQUEL_DIGITS = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6", "vii": "7", "viii": "8", "ix": "9"}


def _numbered(tokens: list[str]) -> list[str]:
    """``tokens`` with Roman sequel numbers as digits: "Mortal Shell II" is "Mortal Shell 2" (2026-12-26).

    The first word is left alone: "V Rising" is not "5 Rising".
    """
    return tokens[:1] + [_SEQUEL_DIGITS.get(token, token) for token in tokens[1:]]


def match_game(items: list[dict], title: str, entities: list[str] | None = None) -> dict | None:
    """The search result whose name is in the headline as a whole phrase, longest name first."""
    title_tokens = _numbered(normalize(title))
    names = proper_names(title, entities)
    best: tuple[int, dict] | None = None
    for item in items:
        tokens = _numbered(normalize(item.get("name")))
        if not tokens or not _contains(title_tokens, tokens):
            continue
        if images_stage.continues_as_another_model(title_tokens, tokens):
            continue  # "Alan Wake" in "Alan Wake 3 announced" is an earlier game, not the one in the news
        if len(tokens) == 1 and tokens not in names:
            continue
        if best is None or len(tokens) > best[0]:
            best = (len(tokens), item)
    return best[1] if best else None


# --- talking to Steam ----------------------------------------------------------------------------


def _json(fetch: Fetch, url: str) -> Any:
    status, _type, body = fetch(url)
    if status != 200:
        raise SteamError(f"{url} answered {status}")
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as error:
        raise SteamError(f"{url} did not return JSON") from error


def search_games(term: str, fetch: Fetch) -> list[dict]:
    """``{"id", "name"}`` for each app the store search returns for ``term``."""
    data = _json(fetch, SEARCH_URL.format(term=urllib.parse.quote(term)))
    results = []
    for item in (data.get("items") if isinstance(data, dict) else None) or []:
        if isinstance(item, dict) and isinstance(item.get("id"), int) and item.get("name"):
            results.append({"id": item["id"], "name": str(item["name"])})
    return results


def game_details(app_id: int, fetch: Fetch) -> dict | None:
    """The app's details when it is a game that may be shown; None for anything else."""
    data = _json(fetch, DETAILS_URL.format(app_id=app_id))
    entry = data.get(str(app_id)) if isinstance(data, dict) else None
    details = entry.get("data") if isinstance(entry, dict) and entry.get("success") else None
    if not isinstance(details, dict) or details.get("type") != "game":
        return None
    descriptors = (details.get("content_descriptors") or {}).get("ids") or []
    if ADULT_DESCRIPTORS & {item for item in descriptors if isinstance(item, int)}:
        return None
    return details


def image_candidates(app_id: int, details: dict) -> list[str]:
    """Picture URLs to try, best first: the wide library art, then screenshots, then the backdrop."""
    urls = [LIBRARY_HERO_URL.format(app_id=app_id)]
    for shot in (details.get("screenshots") or [])[:MAX_SCREENSHOTS]:
        if isinstance(shot, dict) and shot.get("path_full"):
            urls.append(str(shot["path_full"]))
    if details.get("background_raw"):
        urls.append(str(details["background_raw"]))
    return [url for url in urls if allowed_url(url)]


def _picture_kind(url: str, app_id: int) -> str:
    """How the alt text names the picture: the library art is key art, a screenshot is a screenshot."""
    if url == LIBRARY_HERO_URL.format(app_id=app_id):
        return "Key art for"
    if "ss_" in url.rsplit("/", 1)[-1]:
        return "A screenshot of"
    return "Artwork for"


def _credit(details: dict) -> str:
    for key in ("developers", "publishers"):
        names = [str(name).strip() for name in details.get(key) or [] if str(name).strip()]
        if names:
            return ", ".join(names[:2])
    return "Valve"


def find_hero(
    *,
    title: str,
    entities: list[str] | None,
    slug: str,
    public_dir: str | Path,
    fetch: Fetch | None = None,
    settings: dict | None = None,
    image_settings: dict | None = None,
    trace: Callable[[str], None] | None = None,
) -> dict | None:
    """Look up the story's game on Steam and write its picture; return ``{"hero", "path", ...}`` or None.

    ``public_dir`` is the folder the picture goes into (``<public_dir>/images/<slug>.webp``). The
    returned ``hero`` is the front-matter block for the article. Every step is reported through
    ``trace`` (the pipeline log by default; the ``check`` command prints it).
    """
    say = images_stage.guarded_trace(trace or logger.info, logger)
    cfg = settings or load_steam_config()
    if not cfg["enabled"]:
        return None
    fetch = fetch or (lambda url: default_fetch(url, timeout=cfg["timeout_seconds"]))
    try:
        game = None
        series_game = None
        earlier_game = None
        earlier = False
        terms = search_terms(title, entities, cfg["max_queries"])
        series = set(series_names(title, terms))
        say(f"steam: searching for {terms}")
        for term in terms:
            results = search_games(term, fetch)
            listed = f" ({', '.join(item['name'] for item in results[:5])})" if results else ""
            say(f"steam: searched {term!r}: {len(results)} result(s){listed}")
            game = match_game(results, title, entities)
            if game:
                break
            if series_game is None and term in series:
                series_game = (series_match_by_company(results, term, proper_names(title, entities), fetch)
                               or series_match(results, term))
        if game is None and series_game is None:
            # a sequel not on Steam yet ("Wolfenstein 3"): an earlier game of the same series, captioned as such.
            # The series name is searched on its own: "Wolfenstein 3" ranks the 1992 Wolfenstein 3D first.
            for term in terms:
                stem = sequel_stem(term)
                if stem and stem.lower() not in GENERIC_TERMS:
                    results = search_games(stem, fetch)
                    say(f"steam: searched the series {stem!r}: {len(results)} result(s)")
                    earlier_game = series_match(results, stem)
                    if earlier_game:
                        # "Wolfenstein II: The New Colossus" is the "Wolfenstein 2" of the headline, not an earlier game.
                        wanted = _numbered(normalize(term))
                        if _numbered(normalize(earlier_game["name"]))[: len(wanted)] == wanted:
                            game, earlier_game = earlier_game, None
                        break
        if game is None and series_game is not None:
            say(f"steam: the headline is about the {sorted(series)} series; using {series_game['name']}")
            game = series_game
        if game is None and earlier_game is not None:
            say(f"steam: the game in the headline is not on Steam; using an earlier game of its series, {earlier_game['name']}")
            game = earlier_game
            earlier = True
        if game is None:
            say(f"steam: no game in the headline {title!r}")
            return None
        say(f"steam: matched {game['name']} (app {game['id']})")
        details = game_details(game["id"], fetch)
        if details is None:
            say(f"steam: {game['name']} ({game['id']}) is not a game that may be shown (DLC, demo, adult content or no data)")
            return None
        say(f"steam: {game['name']} is a game by {_credit(details)}")
        destination = Path(public_dir) / "images" / f"{slug}.webp"
        # The first Discover-ready picture wins (Steam's wide library art is about 3:1, too thin for
        # a 1200 x 675 crop, so a 16:9 screenshot usually does); the first usable one is the fallback.
        fallback: tuple[str, bytes] | None = None
        chosen, chosen_url = None, ""
        for url in image_candidates(game["id"], details):
            try:
                status, content_type, body = fetch(url)
            except SteamError as error:
                say(f"steam: {error}")
                continue
            say(f"steam: tried {url}: {status} {content_type or '-'}")
            if status != 200 or not content_type.lower().startswith("image/"):
                continue
            try:
                info = images_stage.process_image(body, destination, settings=image_settings)
            except images_stage.ImageError as error:
                say(f"steam: that picture is unusable: {error}")
                continue
            if images_stage.discover_ready(info["width"], info["height"]):
                chosen, chosen_url = info, url
                break
            say(f"steam: {info['width']}x{info['height']} is too thin for a 16:9 crop of 1200x675; trying the next")
            fallback = fallback or (url, body)
        if chosen is None and fallback is not None:
            say(f"steam: no Discover-ready picture; using {fallback[0]}")
            chosen = images_stage.process_image(fallback[1], destination, settings=image_settings)
            chosen_url = fallback[0]
        if chosen is not None:
            info = chosen
            name = str(details.get("name") or game["name"])
            kind = _picture_kind(chosen_url, game["id"])
            hero = {
                "src": f"/images/{slug}.webp",
                "alt": (f"{kind} {name}, an earlier game in the series, from its Steam store page" if earlier
                        else f"{kind} {name} from its Steam store page"),
                "credit": _credit(details),
                "license": "Steam store",
                "sourceUrl": STORE_PAGE_URL.format(app_id=game["id"]),
                "width": info["width"],
                "height": info["height"],
            }
            say(f"steam: {name} ({game['id']}) -> {destination} ({info['width']}x{info['height']}, {info['bytes']} bytes)")
            return {"hero": hero, "path": destination, "app_id": game["id"], "name": name}
        say(f"steam: no usable picture for {game['name']} ({game['id']})")
    except SteamError as error:
        images_stage.guarded_trace(trace or logger.warning, logger)(f"steam: {error}")
    except Exception:  # an image must never stop a story from publishing
        logger.exception("steam: unexpected error")
    return None


# --- a command to check it by hand -------------------------------------------------------------------


def main(argv: list[str] | None = None, *, fetch: Fetch | None = None) -> int:
    """``python -m pipeline.steam check "<headline>"``: try the lookup for one headline and show every step.

    Exit code 0 when a picture was found and passes the hero check, 1 when there is no match or no
    usable picture, 2 when Steam could not be reached.
    """
    import argparse
    import tempfile

    parser = argparse.ArgumentParser(prog="python -m pipeline.steam", description=main.__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="look up the Steam art for a headline")
    check.add_argument("headline", help='the article headline, e.g. "Path of Exile 2 launches on December 11, 2026"')
    check.add_argument("--entity", action="append", default=[], help="an entity of the story (repeatable)")
    check.add_argument("--out", default=None, help="folder to save the picture in (default: a temporary one)")
    args = parser.parse_args(argv)

    lines: list[str] = []

    def trace(message: str) -> None:
        lines.append(message)
        images_stage.safe_print(message)

    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="gx-steam-check-"))
    settings = {**load_steam_config(), "enabled": True}
    result = find_hero(title=args.headline, entities=args.entity, slug="steam-check", public_dir=out,
                       fetch=fetch, settings=settings, trace=trace)
    if result is None:
        unreachable = any("could not reach Steam" in line for line in lines)
        images_stage.safe_print("\nRESULT: Steam could not be reached" if unreachable else "\nRESULT: no picture for this headline")
        return 2 if unreachable else 1
    problems = images_stage.hero_failures(result["hero"], out)
    images_stage.safe_print(f"\nhero: {json.dumps(result['hero'], indent=2)}")
    images_stage.safe_print(f"saved: {result['path']}")
    if problems:
        images_stage.safe_print("hero check FAILED: " + "; ".join(problems))
        return 1
    images_stage.safe_print("hero check: passed\nRESULT: working")
    return 0


if __name__ == "__main__":
    sys.exit(main())
