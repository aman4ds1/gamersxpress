"""Score stage: rank clusters and pick at most one story (PLAN.md section 7.4).

Scoring is code-only (no model): a story earns points for a tier-1 source, for
each distinct outlet owner, and for recency, plus an optional per-category boost
from ``data/topic-performance.json`` when that file exists and a bonus for a
seed headline that carries a news signal (``score.news_verbs`` as a whole word,
or a date such as "November 18"). Only one top
story is considered for coverage, and only when it reaches its score threshold:
``score.min_score_corroborated`` (default 55) for a corroborated cluster with at
least two distinct owners, else ``score.min_score`` (default 65), both from
``config.yaml``. Before scoring, clusters must pass an eligibility gate (no
model call): they need a tier-1 source or at least two distinct owners
(:func:`cluster.confirmable`), their headline must not match a configured
format-exclusion pattern (``score.exclude_title_patterns``) or a blocked topic
(``score.blocked_topics``: lawsuits, backlash, misconduct, guides, roundups and
non-gaming enterprise news, each a named group; politics and layoffs
only when the story is not about the gaming scene or gaming hardware), and they must be
topically relevant. A cluster is relevant when any member comes from a source
whose ``topic`` is "gaming"; otherwise the seed title or the cluster's named
entities must contain a ``relevance.keywords`` phrase as a whole word. Ineligible
clusters are annotated and skipped, never gathered or sent to a model.
:func:`guess_category` maps the story's title and entities to one of the site's
categories so the writer, SEO and cover stages agree on a single category.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import re

import cluster
from gates import load_content_limits
from providers import load_config

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PERFORMANCE_PATH = PROJECT_ROOT / "data" / "topic-performance.json"

DEFAULT_MIN_SCORE = 65
DEFAULT_MIN_SCORE_CORROBORATED = 55
DEFAULT_MAX_CANDIDATES_PER_RUN = 5
#: Candidate diversity: at most this many candidates may share one lead entity
#: per run, so three GTA 6 clusters cannot fill the whole run. The lead entity is
#: the cluster's first non-umbrella primary entity (``score.umbrella_entities``).
DEFAULT_MAX_CANDIDATES_PER_ENTITY = 2
DEFAULT_MODEL_CALL_BUDGET = 12
#: Minimum distinct source URLs a cluster needs to be eligible. config.yaml's
#: ``content_limits.min_sources`` is the single source of truth (shared with the
#: publish gates); this default keeps the pipeline running with a partial config.
DEFAULT_MIN_SOURCES = 2

#: Minimum distinct owners a cluster's countable sources must have to be
#: eligible, from ``score.min_distinct_owners``. Two posts from one publisher
#: are one voice, so a story needs independent owners (see
#: :func:`cluster.distinct_owners`). The score-stage eligibility gate and the
#: run's post-gather readiness check share this value.
DEFAULT_MIN_DISTINCT_OWNERS = 2

DEFAULT_WEIGHTS = {
    "tier1": 40,
    "tier2": 15,
    "owner": 10,
    "max_owners": 4,
    "corroboration": 10,
    "fresh_hours": 6,
    "fresh_bonus": 30,
    "day_hours": 24,
    "day_bonus": 20,
    "two_day_hours": 48,
    "two_day_bonus": 10,
}

#: Format/promotional headlines that are never worth covering, regardless of
#: how confirmable the cluster is. Every entry is a case-insensitive regex.
#: Most use word-boundary anchors so they match whole words or phrases, not
#: substrings: "\bbest deals\b" catches the exact phrase while a bare "deals"
#: is allowed, and "\d+\s?% off" / "up to \d+%" match discounts like "40% off"
#: and "up to 28%". Editable through ``score.exclude_title_patterns`` in
#: config.yaml.
DEFAULT_EXCLUDE_TITLE_PATTERNS = [
    r"\bpodcast\b",
    r"\bshare of the week\b",
    r"\bnext week on xbox\b",
    r"\bthis week on xbox\b",
    r"\binto the omniverse\b",
    r"\bwalkthrough\b",
    r"\bgiveaway\b",
    r"\bfree this weekend\b",
    r"\bfree to play this weekend\b",
    r"\bfree play days\b",
    r"\bindie selects\b",
    r"\bgfn thursday\b",
    r"\bcoming to xbox game pass\b",
    r"\bcoming to game pass\b",
    r"\bto report (?:first|second|third|fourth|fiscal)\b",
    r"\bconference call\b",
    r"\bsale ends\b",
    r"\bbest deals\b",
    r"\d+\s?% off",
    r"up to \d+%",
    r"\bprice drop\b",
    r"\bon sale\b",
    r"\bdiscount code\b",
    r"\bon geforce now\b",
    r"\bplayers' choice\b",
    r"\bpre-order bonus\b",
    r"\bpre-order bonuses\b",
    r"\bblueprint\b",
    r"\bbundle\b",
    r"\bbattle pass\b",
    r"\btwitch drops\b",
    r"\boperator skin\b",
    r"\bweapon skin\b",
    r"\bcall of duty: mobile\b",
    # Affiliate/listicle headlines: "one of these 12 ...", "you'll be needing",
    # gift/buying guides and "best ... upgrades|accessories|deals" roundups are
    # never original news, however confirmable the cluster they join.
    r"\bone of these \d+\b",
    r"\byou['\u2019]ll be needing\b",
    r"\bgift guide\b",
    r"\bbuying guide\b",
    r"\bbest .{0,40}(?:upgrades|accessories|deals)\b",
    # Non-news formats (2026-12-22): reader polls, year-end lists, guides,
    # trackers and deal posts took candidate slots and could never be
    # confirmed. Checked on 625 live feed items: none of the matches were news.
    # Reviews are handled below; the list patterns spare sales charts.
    r"^(?:guide|feature|talking point|poll|opinion|game of the year)\s*:",
    r"\b(?:what|which) (?:are|have|did|do|would|will) (?:you|we all)\b",
    r"\bwhat['\u2019]?s your\b",
    r"\bplay(?:ing)? this weekend\b",
    r"^game of the year\b",
    r"\b(?:my|our|\w+['\u2019]s) game of the year\b",
    r"^(?!.*\b(?:best[- ]?selling|most[- ](?:played|watched|wishlisted|sold)|sales|charts?)\b).*\btop \d+\b.{0,40}\bof (?:20\d\d|the year|all time)\b",
    r"^(?!.*\b(?:best[- ]?selling|most[- ](?:played|watched|wishlisted|sold)|sales|charts?)\b).*\bbest .{0,40}\bof all time\b",
    r"\bbest .{0,30}\bloadout\b",
    r"\bhow to (?:unlock|get|find|beat|complete|fix|farm)\b",
    r"\bguide\s*(?:[-\u2013\u2014:]|$)",
    r"\bresults tracker\b",
    r"\bpatch schedule\b",
    r"\bcoming out this week\b",
    r"\bwhat free games\b",
    r"^(?:save|score|get) (?:up to )?[$\u00a3\u20ac]\d",
    r"\bdeals? (?:roundup|of the day)\b",
    r"\b(?:amazing|great|huge|tons of) (?:\w+ ){0,2}deals\b",
    r"\bgames to buy\b",
    r"\bfeatured build\b",
    r"\bhere['\u2019]s what you (?:can )?get\b",
    # Code pages, "must-play" and best-games lists, "what time" posts (2026-12-26).
    r"\bcodes\s*[(\[]?\s*(?:for\s+)?(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s+20\d\d\b",
    r"^(?:the )?\d+ .{0,20}\bmust-play\b",
    r"^(?!.*\b(?:best[- ]?selling|sales|charts?|awards?|wins?|won|nominees?|nominated)\b)(?:the )?(?:\d+ )?best .{0,40}\bgames (?:of|in) 20\d\d\b",
    r"^what time (?:is|are|does|do|will|can)\b",
    # Questions, checklists and rankings (owner-approved 2026-12-26). Checked on 1,300
    # live pool titles: 49 match, none a news report.
    r"^(?:can|could|should|would|will|is|are|does|do|did|has|have|why|how|who|where|when)\b.*\?$",
    r"\bevery .{0,60}\b(?:so far|explained)$",
    r"^all .{0,50}\b(?:skins|locations|codes)\b(?!.*\b(?:removed|delayed|banned|leaked)\b)",
    r"^\d+ (?:things|games|reasons|ways|moments|secrets|easter eggs)\b.{0,20}\b(?:we|you|that|to)\b",
    r"^(?:the )?best .{0,30}\bgames to play\b",
    r"(?:,\s*ranked\b(?! (?:mode|play|match|queue|season))|\branked$|\branked from\b)",
    r"^(?!.*\b(?:best[- ]?selling|sales|charts?|awards?|wins?|won|nominees?|nominated)\b)the (?:\d+ )?(?:best|worst) .{0,60}\b20\d\d\b",
]

#: Reviews, previews and hands-on pieces (owner-requested 2026-12-23). A game
#: review's headline claim is an opinion, which never confirms, so it only
#: wastes a candidate slot. A review from an outlet trusted for ``own_tests``
#: (its own benchmarks: Tom's Hardware, GamersNexus, ...) is kept, because
#: that outlet can confirm its own test results (docs/PLAN.md stage 6). A
#: headline ending in "review" is kept when it is about a review process
#: ("UK regulator opens review", "under review"). Editable through
#: ``score.exclude_review_title_patterns`` and ``score.exclude_review_url_patterns``.
DEFAULT_EXCLUDE_REVIEW_TITLE_PATTERNS = [
    r"^(?:review|preview|hands-on|impressions)\s*:",
    r"^(?!.*\b(?:under|opens?|launch(?:es|ed)?|begins?|antitrust|regulatory|probe|process)\b)"
    r".*\breview\s*(?:[-\u2013\u2014:&|(]|$)",
    r"\bhands-on\b",
    r"\b(?:preview|impressions)\s*[-\u2013\u2014:]",
]
DEFAULT_EXCLUDE_REVIEW_URL_PATTERNS = [
    r"/(?:reviews?|previews?|hands-on)/",
    r"/review-[^/]*/?$",
    r"-review(?:-\d+)?/?$",
]

#: Link paths that mark a non-news format even when the headline does not
#: (Eurogamer's "...-best-of-2026" essays, /guides/ pages). Matched
#: case-insensitively against the URL path only, never the host. /features/ is
#: left out on purpose: trusted outlets publish interviews there. Editable
#: through ``score.exclude_url_patterns``; an empty list turns this off.
DEFAULT_EXCLUDE_URL_PATTERNS = [
    r"/(?:opinions?|guides?|deals|lists?|best-of)/",
    r"-best-of-20\d\d/?$",
    r"[-/]year-in-review-20\d\d/?$",
]

#: News-signal words a seed headline may carry. A match earns
#: ``score.news_bonus`` points, pushing a borderline single-source story over
#: ``score.min_score`` while a plain story stays below.
DEFAULT_NEWS_BONUS = 10
DEFAULT_NEWS_VERBS: tuple[str, ...] = (
    "launches",
    "release date",
    "price",
    "announces",
    "unveils",
    "acquires",
    "appoints",
    "leadership",
    "delay",
    "delayed",
    "cancels",
    "cancelled",
    "reveals",
    "confirms",
    "launching",
    "arrives",
    "arriving",
    "heading to",
    "coming to",
    "joins",
    "joining",
    "release",
    "released",
    "revealed",
    "officially",
    "update",
    "patch",
)

#: Month names (full or three-letter) used for the date signal. "sept" is
#: included as a common four-letter abbreviation.
_MONTH_NAME = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)

#: Date signal: a month name (full or three-letter) followed by a day number,
#: or a day number followed by a month name. It earns the same bonus as a
#: ``news_verbs`` match, and the bonus is applied once however many signals hit.
NEWS_DATE_SIGNAL_PATTERN = rf"\b{_MONTH_NAME}\b\.?\s+\d{{1,2}}\b|\b\d{{1,2}}\s+{_MONTH_NAME}\b\.?"
_NEWS_DATE_SIGNAL_RE = re.compile(NEWS_DATE_SIGNAL_PATTERN, re.IGNORECASE)

#: Topical relevance phrases (whole word or phrase matches). A cluster whose
#: items come only from "mixed" or unknown sources must contain one of these in
#: its seed title or named entities, or it is off-topic. Editable through the
#: ``relevance`` block in config.yaml.
DEFAULT_RELEVANCE_KEYWORDS: tuple[str, ...] = (
    "game",
    "games",
    "gaming",
    "gamer",
    "console",
    "playstation",
    "ps5",
    "xbox",
    "nintendo",
    "switch",
    "steam",
    "pc",
    "gpu",
    "geforce",
    "rtx",
    "radeon",
    "ryzen",
    "handheld",
    "vr",
    "esports",
    "dlss",
    "fsr",
    "graphics card",
    "graphics cards",
    "video card",
    "cpu",
    "processor",
    "vram",
    "gddr6",
)

# Ordered: the first category whose keywords match wins. More specific before
# the generic "gaming-news" fallback.
CATEGORY_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("playstation", ("playstation", "ps5", "ps4", "sony", "naughty dog", "insomniac", "god of war", "spider-man", "horizon")),
    ("xbox", ("xbox", "microsoft", "game pass", "bethesda", "halo", "forza", "activision", "blizzard")),
    ("nintendo", ("nintendo", "switch", "mario", "zelda", "pokemon", "splatoon", "metroid")),
    ("hardware", ("nvidia", "geforce", "rtx", "radeon", "amd", "ryzen", "intel", "arc", "gpu", "cpu", "snapdragon", "ssd", "steam deck", "graphics card")),
    ("esports", ("esports", "tournament", "championship", "major", "worlds", "val", "esl", "evo")),
    ("pc", ("steam", "epic games", "valve", "cd projekt", "riot games", "league of legends", "dota", "world of warcraft", "valorant", "pc gaming")),
    ("tech", ("openai", "chatgpt", "apple", "meta", "android", "windows", "ai model", "artificial intelligence")),
]
DEFAULT_CATEGORY = "gaming-news"

logger = logging.getLogger("gamersxpress.pipeline.score")


def load_performance(path: str | Path | None = None) -> dict:
    """Optional per-category performance boosts; a missing file means none."""
    path = Path(path) if path else DEFAULT_PERFORMANCE_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if isinstance(raw, dict):
        return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}
    return {}


def guess_category(cluster: dict) -> str:
    """Category for ``cluster``: its derived category, else the keyword map.

    Clusters produced by :func:`cluster.cluster_items` carry a ``category``
    derived from the seed title and entities alone (never from the feed); raw
    ad-hoc cluster dicts fall back to the keyword scanner below.
    """
    derived = cluster.get("category")
    if derived:
        return str(derived)
    haystack = " ".join([str(cluster.get("title") or ""), *[str(e) for e in cluster.get("entities") or []]]).lower()
    for category, keywords in CATEGORY_KEYWORDS:
        if any(keyword in haystack for keyword in keywords):
            return category
    return DEFAULT_CATEGORY


def load_exclude_title_patterns(config: dict | None = None) -> list[str]:
    """Format-exclusion patterns from ``score.exclude_title_patterns``.

    Reads the scoring section of ``config.yaml`` so the list is editable
    without code changes; a missing or malformed entry falls back to
    :data:`DEFAULT_EXCLUDE_TITLE_PATTERNS`.
    """
    if config is None:
        config = load_config()
    patterns = (config.get("score") or {}).get("exclude_title_patterns")
    if isinstance(patterns, list) and patterns:
        return [str(pattern) for pattern in patterns]
    return list(DEFAULT_EXCLUDE_TITLE_PATTERNS)


def load_exclude_url_patterns(config: dict | None = None) -> list[str]:
    """Link-path exclusion patterns from ``score.exclude_url_patterns``.

    A missing or malformed entry falls back to
    :data:`DEFAULT_EXCLUDE_URL_PATTERNS`; an explicit empty list turns URL
    exclusion off.
    """
    if config is None:
        config = load_config()
    patterns = (config.get("score") or {}).get("exclude_url_patterns")
    if isinstance(patterns, list):
        return [str(pattern) for pattern in patterns]
    return list(DEFAULT_EXCLUDE_URL_PATTERNS)


def _pattern_list(config: dict | None, key: str, default: list[str]) -> list[str]:
    if config is None:
        config = load_config()
    patterns = (config.get("score") or {}).get(key)
    if isinstance(patterns, list):
        return [str(pattern) for pattern in patterns]
    return list(default)


def load_exclude_review_title_patterns(config: dict | None = None) -> list[str]:
    """Review headline patterns from ``score.exclude_review_title_patterns`` ([] turns them off)."""
    return _pattern_list(config, "exclude_review_title_patterns", DEFAULT_EXCLUDE_REVIEW_TITLE_PATTERNS)


def load_exclude_review_url_patterns(config: dict | None = None) -> list[str]:
    """Review link-path patterns from ``score.exclude_review_url_patterns`` ([] turns them off)."""
    return _pattern_list(config, "exclude_review_url_patterns", DEFAULT_EXCLUDE_REVIEW_URL_PATTERNS)


def load_own_test_sources(config: dict | None = None) -> frozenset[str]:
    """Lowercased names of sources trusted for ``own_tests``; their reviews are kept."""
    if config is None:
        config = load_config()
    return frozenset(
        str(entry.get("name") or "").strip().lower()
        for entry in (config.get("sources") or [])
        if isinstance(entry, dict) and entry.get("name") and "own_tests" in (entry.get("trusted_for") or [])
    )


def excluded_url_pattern(url: str, patterns: Iterable[str] | None = None) -> str | None:
    """The first URL pattern a link's path matches, else None (host ignored)."""
    path = urlparse(str(url or "")).path
    if not path:
        return None
    return cluster.excluded_title_pattern(path, patterns)


def load_blocked_topics(config: dict | None = None) -> list[tuple[str, str, bool]]:
    """Blocked topics from ``score.blocked_topics`` as ``(group, pattern, unless_gaming)``.

    The config maps a topic name (``labor_and_layoffs``) either to a list of
    headline patterns (always blocked) or to a mapping with ``patterns`` and
    ``unless_gaming: true`` (blocked only when the story is not about the gaming
    scene or gaming hardware). There is no built-in default: a missing or
    malformed block means no topic is blocked, so config.yaml is the single
    source of truth.
    """
    if config is None:
        config = load_config()
    groups = (config.get("score") or {}).get("blocked_topics")
    if not isinstance(groups, dict):
        return []
    topics: list[tuple[str, str, bool]] = []
    for group, spec in groups.items():
        unless_gaming = isinstance(spec, dict) and bool(spec.get("unless_gaming"))
        patterns = spec.get("patterns") if isinstance(spec, dict) else spec
        if not isinstance(patterns, list):
            continue
        topics.extend(
            (str(group), str(pattern), unless_gaming)
            for pattern in patterns
            if str(pattern or "").strip()
        )
    return topics


def load_gaming_scene_keywords(config: dict | None = None) -> list[str]:
    """Gaming-scene keywords from ``score.gaming_scene_keywords`` (none when absent)."""
    if config is None:
        config = load_config()
    keywords = (config.get("score") or {}).get("gaming_scene_keywords")
    if not isinstance(keywords, list):
        return []
    return [str(keyword) for keyword in keywords if str(keyword or "").strip()]


def gaming_scene_cluster(
    cluster_dict: dict,
    *,
    keywords: list[str] | None = None,
    source_topics: dict[str, str] | None = None,
) -> bool:
    """True when a story is about the gaming scene or gaming hardware.

    That is when a member comes from a source whose topic is "gaming", or when the
    seed title, a member's title or a named entity contains a gaming-scene keyword
    as a whole word. Unlike :func:`relevant_cluster`, an empty keyword list means
    "no keyword signal", not "everything is on-topic": this check lifts a block, so
    it must be the stricter one.
    """
    topics = load_source_topics() if source_topics is None else source_topics
    items = [item for item in cluster_dict.get("items") or [] if isinstance(item, dict)]
    if any(topics.get(str(item.get("source_name") or "")) == "gaming" for item in items):
        return True
    keywords = load_gaming_scene_keywords() if keywords is None else keywords
    if not keywords:
        return False
    texts = [str(cluster_dict.get("title") or ""), *(str(item.get("title") or "") for item in items)]
    texts.extend(str(entity) for entity in cluster_dict.get("entities") or [])
    return _matches_any(" ".join(texts), keywords)


def load_relevance_keywords(config: dict | None = None) -> list[str]:
    """Topical relevance phrases from the ``relevance`` block of config.yaml."""
    if config is None:
        config = load_config()
    keywords = (config.get("relevance") or {}).get("keywords")
    if isinstance(keywords, list) and keywords:
        return [str(keyword) for keyword in keywords]
    return list(DEFAULT_RELEVANCE_KEYWORDS)


def load_source_topics(config: dict | None = None) -> dict[str, str]:
    """Map each configured source name to its ``topic`` ("gaming"/"mixed")."""
    if config is None:
        config = load_config()
    topics: dict[str, str] = {}
    for source in config.get("sources") or []:
        if isinstance(source, dict) and source.get("name"):
            topics[str(source["name"])] = str(source.get("topic") or "")
    return topics


def load_news_settings(config: dict | None = None) -> tuple[float, list[str]]:
    """News bonus points and signal phrases from ``score.news_*`` in config.yaml."""
    if config is None:
        config = load_config()
    section = config.get("score") or {}
    bonus = section.get("news_bonus", DEFAULT_NEWS_BONUS)
    if not isinstance(bonus, (int, float)):
        bonus = DEFAULT_NEWS_BONUS
    verbs = section.get("news_verbs")
    if isinstance(verbs, list) and verbs:
        return float(bonus), [str(verb) for verb in verbs]
    return float(bonus), list(DEFAULT_NEWS_VERBS)


def load_min_score_corroborated(config: dict | None = None) -> float:
    """Score threshold for corroborated clusters from ``score.min_score_corroborated``.

    A cluster with at least two distinct owners clears this lower bar; every
    other cluster uses ``score.min_score``. Falls back to
    :data:`DEFAULT_MIN_SCORE_CORROBORATED` when the key is missing or malformed.
    """
    if config is None:
        config = load_config()
    value = (config.get("score") or {}).get("min_score_corroborated")
    if isinstance(value, (int, float)):
        return float(value)
    return float(DEFAULT_MIN_SCORE_CORROBORATED)


def load_min_sources(config: dict | None = None) -> int:
    """Minimum distinct source URLs for eligibility, from ``content_limits``.

    Shared with the publish gates (``pipeline/gates.py``) through
    ``content_limits.min_sources`` in config.yaml, so the score-stage gate and
    the publish gate can never drift apart. Falls back to
    :data:`DEFAULT_MIN_SOURCES` when the value is missing or malformed.
    """
    if config is None:
        return int(load_content_limits().get("min_sources", DEFAULT_MIN_SOURCES))
    section = config.get("content_limits") or {}
    value = section.get("min_sources", DEFAULT_MIN_SOURCES)
    if isinstance(value, (int, float)):
        return int(value)
    return int(DEFAULT_MIN_SOURCES)


def load_min_distinct_owners(config: dict | None = None) -> int:
    """Minimum distinct owners for eligibility, from ``score.min_distinct_owners``.

    Falls back to :data:`DEFAULT_MIN_DISTINCT_OWNERS` when the key is missing or
    malformed. The same value gates the run's post-gather readiness check.
    """
    if config is None:
        return int(DEFAULT_MIN_DISTINCT_OWNERS)
    section = config.get("score") or {}
    value = section.get("min_distinct_owners", DEFAULT_MIN_DISTINCT_OWNERS)
    if isinstance(value, (int, float)):
        return int(value)
    return int(DEFAULT_MIN_DISTINCT_OWNERS)


def _countable_items(cluster_dict: dict) -> list[dict]:
    """Member items that count toward the source floor.

    Items whose feed disabled fetching (``fetchable: false``) and items
    re-attributed to an unconfigured external domain (tier 3) cannot support a
    story, so they never satisfy ``min_sources``.
    """
    countable: list[dict] = []
    for item in cluster_dict.get("items") or []:
        if item.get("fetchable") is False:
            continue
        tier = item.get("tier")
        if tier is not None and str(tier) != "":
            try:
                if int(tier) == 3:
                    continue
            except (TypeError, ValueError):
                pass
        countable.append(item)
    return countable


def source_urls(cluster_dict: dict) -> list[str]:
    """The cluster's distinct, normalized source URLs that count toward eligibility."""
    links = [str(item.get("link") or "") for item in _countable_items(cluster_dict)]
    return cluster._normalized_urls(links)


def source_count(cluster_dict: dict) -> int:
    """How many distinct countable source URLs a cluster has (one-source stories are not eligible)."""
    return len(source_urls(cluster_dict))


def owner_count(cluster_dict: dict) -> int:
    """How many distinct countable owners a cluster has.

    Delegates to :func:`cluster.distinct_owners` so eligibility and the run's
    post-gather readiness check count owners the same way (several posts from one
    publisher count once, and ``fetchable: false``/tier-3 items are ignored).
    """
    return len(cluster.distinct_owners(_countable_items(cluster_dict)))


def filter_excluded_items(
    items: list[dict] | None,
    patterns: Iterable[str] | None = None,
    *,
    url_patterns: Iterable[str] | None = None,
    review_patterns: Iterable[str] | None = None,
    review_url_patterns: Iterable[str] | None = None,
    own_test_sources: Iterable[str] | None = None,
    on_excluded: Any = None,
) -> list[dict]:
    """Drop feed items whose headline or link path marks a non-news format.

    Applied before clustering so a promo headline or a review can never join a
    story and inflate its source count. ``url_patterns`` (default
    :func:`load_exclude_url_patterns`) match the link's path only. Logs one
    line per matched pattern and, when ``on_excluded`` is given, calls
    ``on_excluded(pattern, count)`` for each. A review, preview or hands-on
    item (``review_patterns`` on the headline, ``review_url_patterns`` on the
    path) is dropped too unless its ``source_name`` is in ``own_test_sources``.
    """
    if patterns is None:
        patterns = load_exclude_title_patterns()
    patterns = list(patterns)
    url_patterns = load_exclude_url_patterns() if url_patterns is None else list(url_patterns)
    review_patterns = load_exclude_review_title_patterns() if review_patterns is None else list(review_patterns)
    review_url_patterns = (
        load_exclude_review_url_patterns() if review_url_patterns is None else list(review_url_patterns)
    )
    own_test_sources = frozenset(
        str(name).strip().lower()
        for name in (load_own_test_sources() if own_test_sources is None else own_test_sources)
    )
    kept: list[dict] = []
    counts: dict[str, int] = {}
    for item in items or []:
        pattern = cluster.excluded_title_pattern(str(item.get("title") or ""), patterns)
        if pattern is None and url_patterns:
            pattern = excluded_url_pattern(str(item.get("link") or item.get("url") or ""), url_patterns)
        if pattern is None and str(item.get("source_name") or "").strip().lower() not in own_test_sources:
            pattern = cluster.excluded_title_pattern(str(item.get("title") or ""), review_patterns)
            if pattern is None and review_url_patterns:
                pattern = excluded_url_pattern(str(item.get("link") or item.get("url") or ""), review_url_patterns)
        if pattern is None:
            kept.append(item)
        else:
            counts[pattern] = counts.get(pattern, 0) + 1
    for pattern, count in counts.items():
        logger.info("item exclusion: dropped %d item(s) matching %r", count, pattern)
        if on_excluded is not None:
            on_excluded(pattern, count)
    return kept


def min_score_for(
    cluster_dict: dict,
    *,
    min_score: float = DEFAULT_MIN_SCORE,
    min_score_corroborated: float = DEFAULT_MIN_SCORE_CORROBORATED,
) -> float:
    """The score threshold a cluster must reach to be covered.

    A corroborated cluster (two or more distinct owners) uses the lower
    ``min_score_corroborated``; a single-owner or single-source cluster uses
    ``min_score``.
    """
    owners = cluster_dict.get("owners") or []
    if len(set(owners)) >= 2:
        return float(min_score_corroborated)
    return float(min_score)


def _matches_any(text: str, phrases: Iterable[str]) -> bool:
    """True when ``text`` contains a ``phrases`` entry as a whole word/phrase."""
    haystack = str(text or "").lower()
    for phrase in phrases:
        phrase = str(phrase or "").lower().strip()
        if not phrase:
            continue
        if re.search(rf"\b{re.escape(phrase)}\b", haystack):
            return True
    return False


def has_news_signal(text: str, phrases: Iterable[str] | None = None) -> bool:
    """True when a seed headline carries a news signal.

    A signal is a ``phrases`` entry (``score.news_verbs``) as a whole word, or a
    date like "November 18" / "18 Nov" (see :data:`NEWS_DATE_SIGNAL_PATTERN`).
    Several matches still count as one signal, so the bonus is added once.
    """
    if phrases is None:
        _, phrases = load_news_settings()
    if _matches_any(text, phrases or ()):
        return True
    return _NEWS_DATE_SIGNAL_RE.search(str(text or "")) is not None


def relevant_cluster(
    cluster_dict: dict,
    *,
    keywords: list[str] | None = None,
    source_topics: dict[str, str] | None = None,
) -> bool:
    """A cluster is on-topic when a member source is "gaming", or when its seed
    title or named entities contain a relevance keyword as a whole word.

    ``keywords`` and ``source_topics`` default to the current config values.
    An empty keyword list disables the keyword half of the gate (so a missing
    ``relevance`` block never blocks every non-gaming story).
    """
    topics = load_source_topics() if source_topics is None else source_topics
    member_topics: set[str] = set()
    for item in cluster_dict.get("items") or []:
        topic = topics.get(str(item.get("source_name") or ""))
        if topic:
            member_topics.add(topic)
    if "gaming" in member_topics:
        return True
    if keywords is None:
        keywords = load_relevance_keywords()
    if not keywords:
        return True
    title = str(cluster_dict.get("title") or "")
    entities = [str(entity) for entity in (cluster_dict.get("entities") or [])]
    return _matches_any(" ".join([title, *entities]), keywords)


def ineligible_reason(
    cluster_dict: dict,
    exclude_patterns: list[str] | None = None,
    min_sources: int | None = None,
    min_distinct_owners: int | None = None,
    blocked_topics: list[tuple] | None = None,
    gaming_scene_keywords: list[str] | None = None,
) -> str | None:
    """Why a cluster cannot be gathered, or None when it is eligible.

    A cluster is eligible only when it is confirmable (:func:`cluster.confirmable`),
    has at least ``min_sources`` distinct source URLs, is backed by at least
    ``min_distinct_owners`` distinct owners, its headline matches no
    format-exclusion pattern, and it is topically relevant
    (:func:`relevant_cluster`). Reasons are reported verbatim:
    ``"not confirmable"``, ``"too few sources"``, ``"too few independent owners"``,
    ``"excluded pattern: <pattern>"``, ``"blocked topic: <group> (<pattern>)"`` or
    ``"off-topic"``.
    """
    patterns = load_exclude_title_patterns() if exclude_patterns is None else list(exclude_patterns)
    if min_sources is None:
        min_sources = load_min_sources()
    if min_distinct_owners is None:
        min_distinct_owners = load_min_distinct_owners()
    if not cluster.confirmable(cluster_dict):
        return "not confirmable"
    if source_count(cluster_dict) < int(min_sources):
        return "too few sources"
    if owner_count(cluster_dict) < int(min_distinct_owners):
        return "too few independent owners"
    pattern = cluster.excluded_title_pattern(str(cluster_dict.get("title") or ""), patterns)
    if pattern is not None:
        return f"excluded pattern: {pattern!r}"
    if not relevant_cluster(cluster_dict):
        return "off-topic"
    # After the relevance check: a story that is not about gaming at all is
    # "off-topic"; a blocked topic is a gaming story the site declines to cover.
    topics = load_blocked_topics() if blocked_topics is None else list(blocked_topics)
    topic = cluster.cluster_blocked_topic(
        cluster_dict, topics,
        gaming_scene=gaming_scene_cluster(cluster_dict, keywords=gaming_scene_keywords),
    )
    if topic is not None:
        return f"blocked topic: {topic[0]} ({topic[1]!r})"
    return None


def score_cluster(
    cluster_dict: dict,
    *,
    weights: dict | None = None,
    performance: dict | None = None,
    news_bonus: float | None = None,
    news_verbs: list[str] | None = None,
) -> float:
    weights = {**DEFAULT_WEIGHTS, **(weights or {})}
    tiers = cluster_dict.get("tiers") or []
    score = 0.0
    if 1 in tiers:
        score += weights["tier1"]
    elif 2 in tiers:
        score += weights["tier2"]

    owners = cluster_dict.get("owners") or []
    score += min(len(owners), weights["max_owners"]) * weights["owner"]

    if cluster.confirmable(cluster_dict):
        score += weights["corroboration"]

    age = cluster_dict.get("age_hours")
    if age is not None:
        if age <= weights["fresh_hours"]:
            score += weights["fresh_bonus"]
        elif age <= weights["day_hours"]:
            score += weights["day_bonus"]
        elif age <= weights["two_day_hours"]:
            score += weights["two_day_bonus"]

    if performance:
        boost = performance.get(guess_category(cluster_dict), 0.0)
        score += max(0.0, min(float(boost), 20.0))

    if news_bonus is None or news_verbs is None:
        default_bonus, default_verbs = load_news_settings()
        if news_bonus is None:
            news_bonus = default_bonus
        if news_verbs is None:
            news_verbs = default_verbs
    if has_news_signal(str(cluster_dict.get("title") or ""), news_verbs or ()):
        score += float(news_bonus or 0.0)
    return float(score)


def rank(
    clusters: Iterable[dict],
    *,
    weights: dict | None = None,
    performance: dict | None = None,
    exclude_patterns: list[str] | None = None,
    relevance_keywords: list[str] | None = None,
    source_topics: dict[str, str] | None = None,
    news_bonus: float | None = None,
    news_verbs: list[str] | None = None,
    min_sources: int | None = None,
    min_distinct_owners: int | None = None,
    blocked_topics: list[tuple] | None = None,
    gaming_scene_keywords: list[str] | None = None,
    trusted_alone: bool = False,
) -> list[dict]:
    """Score every cluster and mark which are eligible, best first.

    ``trusted_alone`` (the single-source fallback, :func:`pick_fallback_candidates`) also treats a
    cluster with a source trusted for its own first-hand work as confirmable; the facts stage's
    ``trusted-outlet`` rule still decides whether it confirms.
    """
    patterns = load_exclude_title_patterns() if exclude_patterns is None else list(exclude_patterns)
    topics = load_blocked_topics() if blocked_topics is None else list(blocked_topics)
    if gaming_scene_keywords is None:
        gaming_scene_keywords = load_gaming_scene_keywords()
    if relevance_keywords is None:
        relevance_keywords = load_relevance_keywords()
    if source_topics is None:
        source_topics = load_source_topics()
    if min_sources is None:
        min_sources = load_min_sources()
    if min_distinct_owners is None:
        min_distinct_owners = load_min_distinct_owners()
    # Resolve the news bonus/phrases once for the whole ranking instead of once
    # per cluster, so score_cluster never re-reads config.yaml inside the loop.
    if news_bonus is None or news_verbs is None:
        default_bonus, default_verbs = load_news_settings()
        if news_bonus is None:
            news_bonus = default_bonus
        if news_verbs is None:
            news_verbs = default_verbs
    scored = []
    for cluster_dict in clusters:
        confirmable = cluster.confirmable(cluster_dict) or (trusted_alone and bool(cluster_dict.get("trusted")))
        sources = source_count(cluster_dict)
        owners = owner_count(cluster_dict)
        excluded_by = cluster.excluded_title_pattern(
            str(cluster_dict.get("title") or ""), patterns
        )
        if excluded_by is None:
            topic = cluster.cluster_blocked_topic(
                cluster_dict, topics,
                gaming_scene=gaming_scene_cluster(
                    cluster_dict, keywords=gaming_scene_keywords, source_topics=source_topics
                ),
            )
            if topic is not None:
                excluded_by = f"topic {topic[0]}: {topic[1]}"
        relevant = relevant_cluster(
            cluster_dict, keywords=relevance_keywords, source_topics=source_topics
        )
        scored.append(
            {
                **cluster_dict,
                "category": guess_category(cluster_dict),
                "score": score_cluster(
                    cluster_dict,
                    weights=weights,
                    performance=performance,
                    news_bonus=news_bonus,
                    news_verbs=news_verbs,
                ),
                "confirmable": confirmable,
                "source_count": sources,
                "owner_count": owners,
                "excluded_by": excluded_by,
                "relevant": relevant,
                "eligible": (
                    confirmable and sources >= int(min_sources)
                    and owners >= int(min_distinct_owners)
                    and excluded_by is None and relevant
                ),
            }
        )
    scored.sort(key=lambda cluster_dict: cluster_dict["score"], reverse=True)
    return scored


def pick(
    clusters: Iterable[dict],
    *,
    min_score: float = DEFAULT_MIN_SCORE,
    min_score_corroborated: float | None = None,
    weights: dict | None = None,
    performance: dict | None = None,
    exclude_patterns: list[str] | None = None,
    relevance_keywords: list[str] | None = None,
    source_topics: dict[str, str] | None = None,
    news_bonus: float | None = None,
    news_verbs: list[str] | None = None,
    min_sources: int | None = None,
    min_distinct_owners: int | None = None,
    blocked_topics: list[tuple] | None = None,
    gaming_scene_keywords: list[str] | None = None,
) -> dict | None:
    """Return the highest-scoring eligible cluster that reaches its threshold.

    Each eligible cluster is checked against :func:`min_score_for`: a
    corroborated cluster (two or more distinct owners) needs only
    ``min_score_corroborated`` (``score.min_score_corroborated``, default 55),
    while a single-owner cluster needs ``min_score`` (default 65). Clusters that
    are not confirmable (no tier-1 source and fewer than two distinct owners),
    have fewer than ``content_limits.min_sources`` distinct source URLs, whose
    headline matches a format-exclusion pattern, or that are off-topic are never
    considered, so ineligible stories are never gathered or sent to a model.
    """
    if min_score_corroborated is None:
        min_score_corroborated = load_min_score_corroborated()
    ranked = rank(
        clusters,
        weights=weights,
        performance=performance,
        exclude_patterns=exclude_patterns,
        relevance_keywords=relevance_keywords,
        source_topics=source_topics,
        news_bonus=news_bonus,
        news_verbs=news_verbs,
        min_sources=min_sources,
        min_distinct_owners=min_distinct_owners,
        blocked_topics=blocked_topics,
        gaming_scene_keywords=gaming_scene_keywords,
    )
    eligible = [cluster for cluster in ranked if cluster.get("eligible")]
    if not eligible:
        logger.info("no eligible (confirmable, sourced, relevant) story among %d cluster(s)", len(ranked))
        return None
    for best in eligible:
        threshold = min_score_for(
            best, min_score=min_score, min_score_corroborated=min_score_corroborated
        )
        if best["score"] >= threshold:
            logger.info(
                "selected story %s (score=%.0f, threshold=%.0f, category=%s)",
                best["id"], best["score"], threshold, best["category"],
            )
            return best
    top = eligible[0]
    logger.info(
        "top story scored %.0f, below its threshold; nothing to cover", top["score"]
    )
    return None


def pick_candidates(
    clusters: Iterable[dict],
    *,
    max_candidates: int = DEFAULT_MAX_CANDIDATES_PER_RUN,
    max_candidates_per_entity: int | None = DEFAULT_MAX_CANDIDATES_PER_ENTITY,
    min_score: float = DEFAULT_MIN_SCORE,
    min_score_corroborated: float | None = None,
    weights: dict | None = None,
    performance: dict | None = None,
    exclude_patterns: list[str] | None = None,
    relevance_keywords: list[str] | None = None,
    source_topics: dict[str, str] | None = None,
    news_bonus: float | None = None,
    news_verbs: list[str] | None = None,
    min_sources: int | None = None,
    min_distinct_owners: int | None = None,
    blocked_topics: list[tuple] | None = None,
    gaming_scene_keywords: list[str] | None = None,
) -> list[dict]:
    """Rank once, then walk the ranked list for up to ``max_candidates`` stories.

    Equivalent to calling :func:`pick` repeatedly on the shrinking set — eligible
    clusters are visited in descending score order and each must reach its own
    :func:`min_score_for` threshold — but :func:`rank` runs a single time for the
    whole run instead of once per candidate.

    Diversity: at most ``max_candidates_per_entity`` candidates may share one
    lead entity (:func:`cluster.lead_entity`, the first non-umbrella primary
    entity), so three GTA 6 clusters fill only two slots. Clusters with no lead
    entity are never capped against each other. Order is otherwise unchanged.
    """
    if min_score_corroborated is None:
        min_score_corroborated = load_min_score_corroborated()
    ranked = rank(
        clusters,
        weights=weights,
        performance=performance,
        exclude_patterns=exclude_patterns,
        relevance_keywords=relevance_keywords,
        source_topics=source_topics,
        news_bonus=news_bonus,
        news_verbs=news_verbs,
        min_sources=min_sources,
        min_distinct_owners=min_distinct_owners,
        blocked_topics=blocked_topics,
        gaming_scene_keywords=gaming_scene_keywords,
    )
    eligible = [cluster_dict for cluster_dict in ranked if cluster_dict.get("eligible")]
    if not eligible:
        logger.info(
            "no eligible (confirmable, sourced, relevant) story among %d cluster(s)",
            len(ranked),
        )
        return []
    per_entity_cap = (
        None
        if max_candidates_per_entity is None
        else max(1, int(max_candidates_per_entity))
    )
    picked: list[dict] = []
    entity_counts: dict[str, int] = {}
    for best in eligible:
        if len(picked) >= int(max_candidates):
            break
        key = _lead_entity_key(best)
        if per_entity_cap is not None and key and entity_counts.get(key, 0) >= per_entity_cap:
            logger.info(
                "skipping story %s: lead entity %r already has %d candidate(s)",
                best["id"],
                key,
                entity_counts[key],
            )
            continue
        threshold = min_score_for(
            best, min_score=min_score, min_score_corroborated=min_score_corroborated
        )
        if best["score"] >= threshold:
            logger.info(
                "selected story %s (score=%.0f, threshold=%.0f, category=%s)",
                best["id"], best["score"], threshold, best["category"],
            )
            picked.append(best)
            if key:
                entity_counts[key] = entity_counts.get(key, 0) + 1
    if not picked:
        top = eligible[0]
        logger.info(
            "top story scored %.0f, below its threshold; nothing to cover", top["score"]
        )
    return picked


#: The single-source fallback (owner-requested 2026-12-04, docs/PLAN.md stage 4): stories in these categories
#: from one trusted outlet may be tried when that category has had no article for ``after_hours``.
DEFAULT_SINGLE_SOURCE_FALLBACK = {"enabled": False, "categories": ["esports"], "after_hours": 12.0,
                                  "min_score": 55.0, "max_candidates": 2}


def load_single_source_fallback(config: dict | None = None) -> dict:
    """``score.single_source_fallback`` from config.yaml, over :data:`DEFAULT_SINGLE_SOURCE_FALLBACK`."""
    if config is None:
        config = load_config()
    section = ((config or {}).get("score") or {}).get("single_source_fallback") or {}
    merged = {**DEFAULT_SINGLE_SOURCE_FALLBACK, **(section if isinstance(section, dict) else {})}
    return {
        "enabled": bool(merged["enabled"]),
        "categories": [str(category) for category in merged["categories"] or []],
        "after_hours": float(merged["after_hours"]),
        "min_score": float(merged["min_score"]),
        "max_candidates": int(merged["max_candidates"]),
    }


def fallback_categories(
    settings: dict, articles: Iterable[dict], *, now: dt.datetime
) -> list[str]:
    """The fallback categories with no article published in the last ``after_hours``.

    ``articles`` are the site's article records (``category`` and ``pubDate``). A category that had an
    article in that window has stories with two sources coming in, so it needs no fallback.
    """
    if not settings.get("enabled"):
        return []
    cutoff = now - dt.timedelta(hours=float(settings["after_hours"]))
    recent: set[str] = set()
    for article in articles:
        published = _as_utc(article.get("pubDate"))
        if published is not None and published >= cutoff:
            recent.add(str(article.get("category") or ""))
    return [category for category in settings["categories"] if category not in recent]


def _as_utc(value: object) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        moment = value
    elif isinstance(value, dt.date):
        moment = dt.datetime(value.year, value.month, value.day)
    else:
        try:
            moment = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)


def pick_fallback_candidates(
    clusters: Iterable[dict],
    *,
    categories: Iterable[str],
    max_candidates: int,
    min_score: float,
    exclude: Iterable[str] = (),
    **rank_options: Any,
) -> list[dict]:
    """Single-source stories for the fallback: one owner, a trusted source, in one of ``categories``.

    Each is marked ``single_source_fallback: True``. The rest of eligibility (title patterns, relevance,
    blocked topics) is unchanged, and ``exclude`` holds the ids already picked the normal way.
    """
    wanted = set(categories)
    if not wanted or max_candidates <= 0:
        return []
    skip = set(exclude)
    rank_options = {**rank_options, "min_sources": 1, "min_distinct_owners": 1}
    picked: list[dict] = []
    for candidate in rank(clusters, trusted_alone=True, **rank_options):
        if len(picked) >= int(max_candidates):
            break
        if (
            candidate.get("eligible") and candidate.get("trusted")
            and candidate.get("owner_count") == 1
            and candidate.get("category") in wanted
            and candidate.get("id") not in skip
            and candidate["score"] >= float(min_score)
        ):
            logger.info(
                "single-source fallback: selected story %s (score=%.0f, category=%s)",
                candidate["id"], candidate["score"], candidate["category"],
            )
            picked.append({**candidate, "single_source_fallback": True})
    return picked


def _lead_entity_key(cluster_dict: dict) -> str:
    """The diversity key for one cluster: its lead (non-umbrella) entity.

    Prefers the seed title, so a GTA 6 story keys on "gta 6" while an Xbox Labs
    story keys on "xbox labs" and an Asha Sharma story on "asha sharma". Falls
    back to the cluster's own primary entities when there is no title.
    """
    title = str(cluster_dict.get("title") or "")
    if title:
        lead = cluster.lead_entity(title)
        if lead:
            return lead
    umbrella = cluster.umbrella_entities()
    for entity in cluster_dict.get("entities") or []:
        key = cluster.normalize_title(str(entity))
        if key and key not in umbrella:
            return key
    return ""


__all__ = [
    "CATEGORY_KEYWORDS",
    "DEFAULT_CATEGORY",
    "DEFAULT_EXCLUDE_TITLE_PATTERNS",
    "DEFAULT_EXCLUDE_URL_PATTERNS",
    "DEFAULT_EXCLUDE_REVIEW_TITLE_PATTERNS",
    "DEFAULT_EXCLUDE_REVIEW_URL_PATTERNS",
    "excluded_url_pattern",
    "DEFAULT_MAX_CANDIDATES_PER_RUN",
    "DEFAULT_MAX_CANDIDATES_PER_ENTITY",
    "DEFAULT_MIN_DISTINCT_OWNERS",
    "DEFAULT_MIN_SCORE",
    "DEFAULT_MIN_SCORE_CORROBORATED",
    "DEFAULT_MIN_SOURCES",
    "DEFAULT_MODEL_CALL_BUDGET",
    "DEFAULT_NEWS_BONUS",
    "DEFAULT_NEWS_VERBS",
    "DEFAULT_RELEVANCE_KEYWORDS",
    "DEFAULT_WEIGHTS",
    "NEWS_DATE_SIGNAL_PATTERN",
    "filter_excluded_items",
    "guess_category",
    "has_news_signal",
    "ineligible_reason",
    "load_exclude_title_patterns",
    "load_exclude_url_patterns",
    "load_exclude_review_title_patterns",
    "load_exclude_review_url_patterns",
    "load_own_test_sources",
    "load_min_distinct_owners",
    "load_min_score_corroborated",
    "load_min_sources",
    "load_news_settings",
    "load_performance",
    "gaming_scene_cluster",
    "load_blocked_topics",
    "load_gaming_scene_keywords",
    "load_relevance_keywords",
    "load_source_topics",
    "min_score_for",
    "owner_count",
    "pick",
    "pick_candidates",
    "rank",
    "relevant_cluster",
    "score_cluster",
    "source_count",
    "source_urls",
]
