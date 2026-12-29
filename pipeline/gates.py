"""Publish gates: the code-only checks an article must pass before it ships.

PLAN.md section 9. Nothing here trusts a model: every gate reads the finished
Markdown, the facts sheet and the verifier's report and returns a pass/fail
verdict. A single failure blocks publishing; warnings are recorded but do not
block. The gates are:

* **Schema and lengths** (``src/content.config.ts``): title/description lengths,
  category in the site enum, non-empty tags/entities, >= 2 distinct http(s)
  sources, and ``imageAlt`` whenever ``image`` is set.
* **Structure**: at least ``content_limits.min_words`` words, at most one H1, no
  skipped heading levels, and no body ``Sources`` section (the page renders
  sources from front matter).
* **Leaks**: no pipeline detail in the body: the repair prompt's facts-sheet
  heading, numbered fact ids (``F1:``), facts-sheet JSON keys or a raw JSON
  block (see :data:`LEAK_PATTERNS`).
* **Sources**: every source URL is http(s), distinct, present in the facts
  sheet, and rendered by the news page template.
* **Text overlap**: the article must not lift n-grams from the gathered source
  text (configurable n-gram size and max ratio).
* **Banned phrases** from ``config.yaml`` (title, description or body).
* **Draft quality** (config switches under ``gates``): no date/number token
  repeated past ``max_repeat_tokens``, no near-duplicate sentence pairs, no
  dangling anaphoric opener, no circular attribution, no thin H2 section, no
  repetitive outlet openers past ``max_same_opener``, an outlet's name anywhere in
  the title, description or body (outlets belong only in the front matter
  ``sources``), and every front-matter
  entity (plus the facts sheet's top primary entity) named in the article.
* **Duplicates**: no duplicate slug or title, and no near-duplicate title inside
  the configurable window.
* **Links**: every internal ``/news/<slug>`` link resolves to an article; every
  source URL resolves (404/410 fail, 403/429/timeout warn).
* **Verify report**: the verifier stage must have passed for this story.
* **Model families**: the writer and verifier families must differ.
* **Site checks**: the repo's own ``checks/check-articles.mjs`` runner.

Network (source link checks) and the Node site check are injectable so dry runs
and tests never touch the network or shell out.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import shutil
import subprocess
import tempfile
import unicodedata
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

import images as images_stage
from cluster import load_known_names, similarity, story_phrases

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = Path(__file__).resolve().with_name("config.yaml")
DEFAULT_ARTICLES_DIR = PROJECT_ROOT / "src" / "content" / "articles"
DEFAULT_PAGE_TEMPLATE = PROJECT_ROOT / "src" / "pages" / "news" / "[id].astro"
DEFAULT_CHECKS_DIR = PROJECT_ROOT / "checks"
USER_AGENT = "GamersXpress/0.1 (+https://gamersxpress.com; news-pipeline)"
LINK_TIMEOUT_SECONDS = 20

ALLOWED_CATEGORIES = (
    "gaming-news", "pc", "playstation", "xbox", "nintendo",
    "hardware", "tech", "esports",
)

logger = logging.getLogger("gamersxpress.pipeline.gates")

_FRONT_MATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)
_FENCE_BLOCK_RE = re.compile(r"^\s*```[^\n]*\n.*?^\s*```", re.M | re.DOTALL)
_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_HREF_RE = re.compile(r"\]\(([^)]+)\)")
_SOURCES_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+sources\s*$", re.IGNORECASE | re.MULTILINE)

#: Pipeline detail that must never reach reader text. The repair prompt shows
#: the writer a numbered facts sheet (F1, F2, ...) and a JSON-ish sheet; a model
#: sometimes echoes that block back into the article. None of it is article
#: prose, so any hit fails the gate. Patterns are searched in the body only.
LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("a facts-sheet heading", re.compile(r"(?im)^\s{0,3}#{1,6}\s+facts\b")),
    ("the phrase 'facts sheet'", re.compile(r"(?i)\bfacts\s+sheet\b")),
    ("a numbered fact line (F1:)", re.compile(r"(?m)^\s*F\d+\s*:")),
    (
        "a facts-sheet JSON key",
        re.compile(r"(?i)\b(?:source_urls|kind|origin|confidence)\b[\"']?\s*:"),
    ),
    ("a raw JSON block", re.compile(r"(?ms)^\s*```(?:json)?\s*\n\s*[\{\[]")),
)


def find_leaks(body: str) -> list[str]:
    """Reasons for pipeline detail (facts sheet, fact ids, JSON) found in ``body``."""
    reasons: list[str] = []
    for label, pattern in LEAK_PATTERNS:
        match = pattern.search(body or "")
        if match:
            snippet = " ".join(match.group(0).split())[:80]
            reasons.append(f"body leaks pipeline detail ({label}): {snippet!r}")
    return reasons

# Fallback content limits used only when ``content_limits`` is missing from
# config.yaml. config.yaml is the single source of truth, shared with the SEO
# stage and checks/check-articles.mjs; these defaults keep the pipeline running
# with a partial config.
DEFAULT_CONTENT_LIMITS: dict[str, int] = {
    "max_title": 65,
    "min_description": 70,
    "max_description": 160,
    "min_words": 200,
    "min_sources": 2,
}

DEFAULT_GATES: dict[str, Any] = {
    "max_title": DEFAULT_CONTENT_LIMITS["max_title"],
    "min_description": DEFAULT_CONTENT_LIMITS["min_description"],
    "max_description": DEFAULT_CONTENT_LIMITS["max_description"],
    "min_words": DEFAULT_CONTENT_LIMITS["min_words"],
    "min_sources": DEFAULT_CONTENT_LIMITS["min_sources"],
    "overlap": {"ngram": 8, "max_ratio": 0.2},
    "near_duplicate": {"title_similarity": 0.8, "window_days": 7, "shared_entity_body_overlap": 0.3},
    "banned_phrases": [],
    # Draft-quality gates. Each ``check_*`` switch turns one gate off; the two
    # numeric limits are the per-gate thresholds.
    "check_repeated_facts": True,
    "max_repeat_tokens": 2,
    "check_near_duplicate_sentences": True,
    "near_duplicate_threshold": 0.7,
    "check_dangling_references": True,
    "check_circular_attribution": True,
    "check_thin_sections": True,
    "check_opener_variety": True,
    "max_same_opener": 3,
    "check_outlet_names": True,
    "check_entity_mentions": True,
    "check_hero": True,
}

# Reader-text rules shared with the SEO stage (``pipeline/seo.py``). config.yaml
# is the single source of truth; these defaults keep the pipeline running with a
# partial config.
DEFAULT_RULES: dict[str, tuple[str, ...]] = {
    "relative_time_phrases": (
        "today", "tonight", "now", "currently", "this week", "this weekend",
        "yesterday", "tomorrow", "recently", "soon", "next week",
    ),
    "offer_phrases": (
        "sale", "discount", "game trial", "free weekend", "free to play",
        "free play", "play free", "% off",
    ),
    "contrast_phrases": ("rather than", "instead of"),
    "generic_attribution_phrases": (
        "the team", "the studio", "the developer", "the developers",
        "the narrative team", "narrative team", "the dev team", "dev team",
        "the design team", "design team",
    ),
    "completeness_words": ("full", "complete"),
}

# Origin words that mark a claim's origin as an organisation rather than a
# person the writer can quote by name.
_ORG_ORIGIN_WORDS = frozenset({
    "works", "studio", "studios", "games", "game", "entertainment", "inc",
    "ltd", "llc", "corp", "corporation", "company", "team", "interactive",
    "media", "software", "systems", "blog", "news",
})

# A quoted span (straight or curly double quotes) is a name, not reader text;
# relative-time words inside it are ignored.
_QUOTED_SPAN_RE = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')
# A capitalized "Now" in a title-cased name joined by "&" ("Now & Later Packs") is part of a product name,
# not a word that will expire. Only this shape is protected: "Now Playing" or a sentence-initial "Now ..."
# stay relative-time wording.
_PROTECTED_NAME_RE = re.compile(r"\bNow\s*(?:&|&amp;)\s*[A-Z][\w'’-]*(?:\s+[A-Z][\w'’-]*)*")


def protected_name_spans(text: object) -> list[tuple[int, int]]:
    """Character spans of names whose relative-time word is part of the name."""
    return [match.span() for match in _PROTECTED_NAME_RE.finditer(str(text or ""))]


def strip_protected_names(text: object) -> str:
    """``text`` with protected names blanked, for relative-time matching (call before lowercasing)."""
    return _PROTECTED_NAME_RE.sub(" ", str(text or ""))


_ALNUM_RE = re.compile(r"[a-z0-9]+")
_MONTH_RE = re.compile(
    r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")

_MONTHS_PATTERN = (
    "January|February|March|April|May|June|July|August|"
    "September|October|November|December"
)
#: Date expressions for the repetition gate. Each spec pairs a pattern with a
#: key function that normalises the match (so "13 October" and "October 13"
#: count as the same fact) and the surface form shown in the failure message.
_DATE_SPECS: tuple[tuple[re.Pattern[str], Callable[[re.Match], str]], ...] = (
    (
        re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
        lambda match: match.group(0).lower(),
    ),
    (
        re.compile(
            rf"\b({_MONTHS_PATTERN})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(?:19|20)\d{{2}}\b)?",
            re.IGNORECASE,
        ),
        lambda match: f"{match.group(1).lower()} {match.group(2)}",
    ),
    (
        re.compile(
            rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTHS_PATTERN})\.?\b(?:,?\s+(?:19|20)\d{{2}}\b)?",
            re.IGNORECASE,
        ),
        lambda match: f"{match.group(2).lower()} {match.group(1)}",
    ),
)
#: A number token: three or more digits (commas allowed, e.g. "1,299").
_NUMBER_TOKEN_RE = re.compile(r"\b\d[\d,]{2,}\b")
#: A bare calendar year ("2026"). A year is not a figure that can be repeated.
_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")

#: Words that carry no content for the near-duplicate sentence check.
_CONTENT_STOPWORDS = frozenset(
    """
    a about above after again against all am an and any are as at be because been
    before being below between both but by can could did do does doing down during
    each few for from further had has have having he her here hers herself him
    himself his how i if in into is it its itself just me more most my myself no
    nor not of off on once only or other our ours ourselves out over own same she
    should so some such than that the their theirs them themselves then there
    these they this those through to too under until up very was we were what
    when where which while who whom why will with would you your yours yourself
    yourselves also even well still back one two new first last
    """.split()
)

#: Openers that refer back to something the article must have stated. The
#: second element is the noun the opener refers to; ``None`` means any of
#: :data:`REFERENCE_NOUNS` will do.
ANAPHORIC_OPENERS: tuple[tuple[str, str | None], ...] = (
    ("beside this", None),
    ("besides this", None),
    ("this prediction", "prediction"),
    ("this rumor", "rumor"),
    ("this claim", "claim"),
    ("that claim", "claim"),
    ("these claims", "claim"),
    ("the above", None),
    ("as noted", None),
    ("as mentioned", None),
)

#: The nouns an anaphoric opener can refer back to.
REFERENCE_NOUNS: tuple[str, ...] = (
    "prediction", "rumor", "claim", "estimate", "report", "figure", "number",
    "statement",
)

#: "<Name> said that <Name>" with the same name on both sides.
_CIRCULAR_VERB_RE = re.compile(
    r"\b(stated|said|announced|confirmed|reported)\s+that\b", re.IGNORECASE
)
_CIRCULAR_NAME_BEFORE_RE = re.compile(
    r"([A-Za-z][\w'\u2019.-]*(?:\s+[A-Za-z][\w'\u2019.-]*){0,3})\s*$"
)

#: Sentences opening with an outlet name followed by a reporting verb.
_OUTLET_OPENER_RE = re.compile(
    r"^\W*([A-Z][\w'\u2019.-]*(?:\s+[A-Z][\w'\u2019.-]*){0,3})"
    r"\s+(?:reports|reported|says|said)(?![\w-])"
)


@dataclass
class GateResult:
    """Aggregate verdict for one article."""

    passed: bool
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    skips: list[str] = field(default_factory=list)
    checks: dict[str, dict] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "failures": self.failures,
            "warnings": self.warnings,
            "skips": self.skips,
            "checks": self.checks,
        }


def load_content_limits(path: str | Path | None = None) -> dict:
    """Read the shared content length limits from ``content_limits`` in config.yaml.

    These limits (title/description lengths, the minimum body word count and the
    minimum source count) are the single source of truth shared by the scoring
    stage (``pipeline/score.py``), the SEO stage (``pipeline/seo.py``), these
    publish gates and ``checks/check-articles.mjs``. Missing keys fall back to
    :data:`DEFAULT_CONTENT_LIMITS`.
    """
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    section = raw.get("content_limits") or {}
    if not isinstance(section, dict):
        section = {}
    return {key: int(section.get(key, default)) for key, default in DEFAULT_CONTENT_LIMITS.items()}


def load_content_rules(path: str | Path | None = None) -> dict:
    """Read the reader-text phrase rules from the ``gates`` block in config.yaml.

    These lists (relative-time words, offer phrases, contrast phrases, generic
    attributions and completeness words) are shared by these gates and the SEO
    snippet validation in ``pipeline/seo.py``. Missing keys fall back to
    :data:`DEFAULT_RULES`.
    """
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    section = raw.get("gates") or {}
    if not isinstance(section, dict):
        section = {}
    rules: dict[str, tuple[str, ...]] = {}
    for key, defaults in DEFAULT_RULES.items():
        values = section.get(key)
        if isinstance(values, (list, tuple)):
            rules[key] = tuple(str(value) for value in values if str(value).strip())
        else:
            rules[key] = defaults
    return rules


def load_gates_config(path: str | Path | None = None) -> dict:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raw = {}
    section = raw.get("gates") or {}
    limits = load_content_limits(path)
    config = {
        "max_title": limits["max_title"],
        "min_description": limits["min_description"],
        "max_description": limits["max_description"],
        "min_words": limits["min_words"],
        "min_sources": limits["min_sources"],
        "banned_phrases": [str(p).lower() for p in section.get("banned_phrases") or []],
    }
    config.update(load_content_rules(path))
    overlap = section.get("overlap") or {}
    config["overlap"] = {
        "ngram": int(overlap.get("ngram", DEFAULT_GATES["overlap"]["ngram"])),
        "max_ratio": float(overlap.get("max_ratio", DEFAULT_GATES["overlap"]["max_ratio"])),
    }
    near = section.get("near_duplicate") or {}
    config["near_duplicate"] = {
        "title_similarity": float(near.get("title_similarity", DEFAULT_GATES["near_duplicate"]["title_similarity"])),
        "window_days": int(near.get("window_days", DEFAULT_GATES["near_duplicate"]["window_days"])),
        "shared_entity_body_overlap": float(
            near.get("shared_entity_body_overlap", DEFAULT_GATES["near_duplicate"]["shared_entity_body_overlap"])
        ),
    }
    for key in (
        "check_repeated_facts",
        "check_near_duplicate_sentences",
        "check_dangling_references",
        "check_circular_attribution",
        "check_thin_sections",
        "check_opener_variety",
        "check_outlet_names",
        "check_entity_mentions",
        "check_hero",
    ):
        value = section.get(key, DEFAULT_GATES[key])
        config[key] = value if isinstance(value, bool) else DEFAULT_GATES[key]
    config["max_repeat_tokens"] = int(section.get("max_repeat_tokens", DEFAULT_GATES["max_repeat_tokens"]))
    config["max_same_opener"] = int(section.get("max_same_opener", DEFAULT_GATES["max_same_opener"]))
    threshold = section.get("near_duplicate_threshold", DEFAULT_GATES["near_duplicate_threshold"])
    try:
        threshold = float(threshold)
    except (TypeError, ValueError):
        threshold = DEFAULT_GATES["near_duplicate_threshold"]
    config["near_duplicate_threshold"] = (
        threshold if 0.0 < threshold <= 1.0 else DEFAULT_GATES["near_duplicate_threshold"]
    )
    return config


# --- parsing helpers ---------------------------------------------------------


def parse_front_matter(article: str) -> tuple[dict, str]:
    match = _FRONT_MATTER_RE.match(article or "")
    if not match:
        return {}, article or ""
    try:
        front = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        front = {}
    return (front if isinstance(front, dict) else {}), match.group(2)


def _count_words(body: str) -> int:
    text = _FENCE_BLOCK_RE.sub(" ", body)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.M)
    text = re.sub(r"^\s{0,3}>\s?", "", text, flags=re.M)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.M)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.M)
    text = re.sub(r"\*\*|__|~~|`", "", text)
    return len([word for word in text.split() if word])


def _headings(body: str) -> list[tuple[int, str]]:
    headings: list[tuple[int, str]] = []
    in_fence = False
    for line in body.splitlines():
        if re.match(r"^\s*```", line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if match:
            headings.append((len(match.group(1)), match.group(2)))
    return headings


def _ngrams(words: list[str], n: int) -> set[tuple]:
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def gathered_texts(gathered: dict | None) -> list[str]:
    """The extracted text of each gathered source (what the overlap gate compares against)."""
    return [str((source or {}).get("text") or "") for source in (gathered or {}).get("sources") or []]


def overlap_sentences(body: str, source_texts: list[str], ngram: int, target_ratio: float) -> list[dict]:
    """The most-copied sentences, enough of them to bring the overlap under ``target_ratio``.

    Returns ``{"sentence", "copied"}`` (``copied`` = its ``ngram``-word runs found in
    the sources), most-copied first, or [] when the article is already under the
    target. The publish gate fails an article over its limit with no way back, so
    these go to the one repair pass to be rewritten in the writer's own words.
    """
    source_grams: set[tuple] = set()
    for text in source_texts:
        source_grams |= _ngrams(_WORD_RE.findall(str(text).lower()), ngram)
    if not source_grams:
        return []
    rows = []
    for sentence in _sentences(body):
        if sentence.lstrip().startswith("#"):
            continue
        grams = _ngrams(_WORD_RE.findall(sentence.lower()), ngram)
        rows.append((sentence, grams, len(grams & source_grams)))
    total = sum(len(g) for _s, g, _c in rows)
    copied = sum(c for _s, _g, c in rows)
    if not total:
        return []
    flagged: list[dict] = []
    for sentence, _grams, count in sorted(rows, key=lambda row: -row[2]):
        if count == 0 or copied / total <= target_ratio:
            break
        flagged.append({"sentence": sentence, "copied": count})
        copied -= count
    return flagged


def overlap_ratio(body: str, sources_texts: list[str], ngram: int) -> float:
    body_ngrams = _ngrams(_WORD_RE.findall(body.lower()), ngram)
    if not body_ngrams:
        return 0.0
    source_ngrams: set[tuple] = set()
    for text in sources_texts:
        source_ngrams |= _ngrams(_WORD_RE.findall(str(text).lower()), ngram)
    if not source_ngrams:
        return 0.0
    return len(body_ngrams & source_ngrams) / len(body_ngrams)


def _internal_slugs(body: str) -> list[str]:
    slugs: list[str] = []
    for href in _HREF_RE.findall(body):
        href = href.strip().strip("<>").split("#")[0].split("?")[0]
        if href.startswith("/news/"):
            slug = href[len("/news/") :].strip("/")
            if slug:
                slugs.append(slug)
    return slugs


def _is_http_url(value: Any) -> bool:
    return isinstance(value, str) and bool(re.match(r"^https?://\S+$", value))


def _parse_time(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.timezone.utc)
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


# --- reader-text rule helpers -------------------------------------------------


def _phrase_hits(text: str, phrases: Iterable[str]) -> list[str]:
    """Phrases present in ``text`` on word boundaries, ignoring quoted spans."""
    haystack = _QUOTED_SPAN_RE.sub(" ", strip_protected_names(text)).lower()
    hits: list[str] = []
    for phrase in phrases:
        phrase = str(phrase).strip().lower()
        if not phrase:
            continue
        if re.search(rf"(?<![\w-]){re.escape(phrase)}(?![\w-])", haystack):
            hits.append(phrase)
    return hits


#: Offer phrases that need more than a substring match. "sale" must be the word itself: "sales made on
#: Steam" and "4 million copies in sales" are revenue figures, and "wholesale" or "resale" are not offers.
#: "sale of ..." ("the sale of 4 million copies", "the sale of the studio") is a transaction, not a
#: promotion; a promotion "of up to 50% off" is still caught by the "% off" phrase. Every other phrase
#: stays a substring match on purpose ("discount" is meant to catch "discounted" and "discounts").
_OFFER_WORD_PATTERNS = {
    "sale": re.compile(r"(?<![a-z0-9_])sale(?![a-z0-9_])(?! of\b)"),
}


def _offer_in(lowered_sentence: str, phrase: str) -> bool:
    """Whether the (lowercased) sentence contains the offer phrase in the sense the rule is about."""
    pattern = _OFFER_WORD_PATTERNS.get(phrase)
    return bool(pattern.search(lowered_sentence)) if pattern else phrase in lowered_sentence


def _facts_claim_text(facts: dict | None) -> str:
    """The claim and value text of every claim in the sheet, joined."""
    parts: list[str] = []
    for claim in (facts or {}).get("claims") or []:
        parts.append(str(claim.get("claim", "")))
        parts.append(str(claim.get("value", "")))
    return "\n".join(parts)


#: Where one reader sentence ends: after terminal punctuation, or at a line break.
#: "a.m." and "p.m." do not end a sentence ("discounted at 12 a.m. on November 16"
#: is one sentence, so its date stays with its offer). The repair validator in
#: write.py splits with this same pattern, so flagged sentences line up.
SENTENCE_SPLIT_RE = re.compile(r"(?<!\b[aApP]\.[mM]\.)(?<=[.!?])\s+|\n+")


def _sentences(body: str) -> list[str]:
    """Reader sentences in ``body`` (blank lines and terminal punctuation)."""
    text = _FENCE_BLOCK_RE.sub(" ", body or "")
    return [part.strip() for part in SENTENCE_SPLIT_RE.split(text) if part.strip()]


def _date_token(sentence: str) -> str | None:
    """The first calendar date token in ``sentence`` (month, ISO date or year)."""
    for pattern in (_ISO_DATE_RE, _MONTH_RE, _YEAR_RE):
        match = pattern.search(sentence)
        if match:
            return match.group(0)
    return None


_MARKDOWN_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def reader_text(text: str) -> str:
    """``text`` as a reader sees it: every Markdown link or image reduced to its text, the address dropped."""
    return _MARKDOWN_LINK_RE.sub(r"\1", str(text or ""))


def _has_fact_calendar_date(body: str, facts_text: str) -> bool:
    """Whether ``body`` names a month or ISO date that the (lowercased) facts text also states."""
    text = _FENCE_BLOCK_RE.sub(" ", body or "")
    return any(
        match.group(0).lower() in facts_text
        for pattern in (_ISO_DATE_RE, _MONTH_RE)
        for match in pattern.finditer(text)
    )


#: Organization match keys from ``data/orgs.json``; loaded once per process.
_ORGANIZATION_KEYS: frozenset[str] | None = None


def _origin_match_key(origin: object) -> str:
    """Punctuation-free, lowercased key for an origin name."""
    text = re.sub(r"['\u2019]s\b", "", str(origin or "").lower())
    return " ".join(_ALNUM_RE.findall(_fold(text)))


def _organization_keys() -> frozenset[str]:
    """Known organization match keys from ``data/orgs.json`` (cached)."""
    global _ORGANIZATION_KEYS
    if _ORGANIZATION_KEYS is not None:
        return _ORGANIZATION_KEYS
    path = PROJECT_ROOT / "data" / "orgs.json"
    keys: set[str] = set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    raw = data.get("organizations") if isinstance(data, dict) else data
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                key = _origin_match_key(entry)
                if key:
                    keys.add(key)
            elif isinstance(entry, dict):
                for name in [entry.get("canonical"), *(entry.get("aliases") or [])]:
                    key = _origin_match_key(name)
                    if key:
                        keys.add(key)
    _ORGANIZATION_KEYS = frozenset(keys)
    return _ORGANIZATION_KEYS


def _origin_is_organization(origin: str) -> bool:
    """True when ``origin`` names a known organization, not a person."""
    key = _origin_match_key(origin)
    if not key:
        return False
    if key in _organization_keys():
        return True
    return any(word in _ORG_ORIGIN_WORDS for word in key.split())


def _is_person_origin(origin: str) -> bool:
    """True when a claim origin looks like a named person, not an organisation."""
    if not _WORD_RE.findall(str(origin or "").lower()):
        return False
    return not _origin_is_organization(origin)


def _claim_person_speaker(claim: dict) -> bool:
    """True when a claim's named speaker is a person the writer can quote."""
    origin = str(claim.get("origin") or "").strip()
    if not origin or origin.lower() == "unstated":
        return False
    speaker_type = str(claim.get("speaker_type") or "").strip().lower()
    if speaker_type == "person":
        return True
    if speaker_type in ("organization", "outlet", "anonymous"):
        return False
    return _is_person_origin(origin)


#: Verbs that turn a following generic group name into the speaker of a statement.
_SPEECH_VERBS = (
    "said", "says", "say", "stated", "states", "state", "told", "tells",
    "confirmed", "confirms", "announced", "announces", "noted", "notes",
    "added", "adds", "explained", "explains", "revealed", "reveals",
    "claimed", "claims", "argued", "argues", "wrote", "writes", "commented",
    "comments", "insisted", "insists", "hopes", "hope", "wants", "want",
)
_SPEECH_VERB_PATTERN = "|".join(_SPEECH_VERBS)


def _generic_phrase_used_as_speaker(sentence: str, phrase: str) -> bool:
    """True when ``phrase`` names the speaker of a statement in ``sentence``.

    A plain mention ("is the developer of the title") is not attribution. The
    group must be introduced by "according to", followed within three words by a
    speech verb, or be the agent of a passive attribution ("explained by the
    team").
    """
    escaped = re.escape(phrase)
    text = str(sentence or "")
    if re.search(
        rf"(?<![\w-]){escaped}(?![\w-])(?:\s+[A-Za-z0-9'\u2019-]+){{0,3}}\s+"
        rf"(?:{_SPEECH_VERB_PATTERN})\b",
        text,
        re.IGNORECASE,
    ):
        return True
    if re.search(rf"\baccording\s+to\s+{escaped}\b", text, re.IGNORECASE):
        return True
    return bool(
        re.search(
            rf"\b(?:{_SPEECH_VERB_PATTERN})\s+by\s+{escaped}\b",
            text,
            re.IGNORECASE,
        )
    )


def _claim_source_names(claim: dict, sources: object) -> set[str]:
    """Display names of the sources a claim cites."""
    urls = claim.get("source_urls")
    if not isinstance(urls, list):
        single = claim.get("source_url")
        urls = [single] if single else []
    wanted = {_normalize(str(url)) for url in urls if url}
    names: set[str] = set()
    for source in sources if isinstance(sources, list) else []:
        if not isinstance(source, dict):
            continue
        link = source.get("link") or source.get("url")
        name = source.get("source_name") or source.get("name")
        if isinstance(link, str) and isinstance(name, str) and name and _normalize(link) in wanted:
            names.add(name)
    return names


def _names_origin(sentence: str, claim: dict, sources: object) -> bool:
    """True when ``sentence`` names the claim's origin or its source's name."""
    tokens = tuple(re.findall(r"[a-z0-9]+", _fold(sentence)))
    if not tokens:
        return False
    origin = str(claim.get("origin") or "").strip()
    candidates: set[str] = set()
    if origin and origin.lower() != "unstated":
        candidates.add(origin)
        if _is_person_origin(origin):
            surname = re.findall(r"[a-z0-9]+", _fold(origin))
            if len(surname) > 1:
                candidates.add(surname[-1])
    candidates.update(_claim_source_names(claim, sources))
    for name in candidates:
        needle = tuple(re.findall(r"[a-z0-9]+", _fold(name)))
        if needle and _contains_run(tokens, needle):
            return True
    return False


def _opinion_origin_failures(body: str, facts: dict | None) -> list[str]:
    """Opinion claims whose best-matching body sentence credits someone else."""
    failures: list[str] = []
    sentences = _sentences(body)
    source_list = (facts or {}).get("sources")
    for claim in (facts or {}).get("claims") or []:
        if not isinstance(claim, dict) or str(claim.get("kind") or "").lower() != "opinion":
            continue
        origin = str(claim.get("origin") or "").strip()
        if not origin or origin.lower() == "unstated":
            continue
        value_words = _content_words(str(claim.get("value") or ""))
        if len(value_words) < 4:
            continue
        best_sentence = None
        best_score = 0.0
        for sentence in sentences:
            sentence_words = _content_words(sentence)
            if not sentence_words:
                continue
            score = len(value_words & sentence_words) / len(value_words)
            if score > best_score:
                best_score = score
                best_sentence = sentence
        if best_sentence is None or best_score < 0.6:
            continue
        if not _names_origin(best_sentence, claim, source_list):
            failures.append(
                f"opinion by {origin!r} is not attributed to them: {best_sentence!r}"
            )
    return failures


def _fold(text: str) -> str:
    """Lowercased ASCII text with accents folded away (for tolerant matching)."""
    return unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()


_PS_SHORT_RE = re.compile(r"\bps([1-5])\b", re.I)


def _entity_tokens(text: str) -> tuple[str, ...]:
    """Lowercased ASCII alphanumeric tokens, accents folded away; "PS5" is "PlayStation 5" (Sony PS6, 2026-12-23)."""
    return tuple(_ALNUM_RE.findall(_PS_SHORT_RE.sub(r"playstation \1", _fold(text))))


def _is_subsequence(needle: tuple[str, ...], haystack: tuple[str, ...]) -> bool:
    if not needle:
        return True
    iterator = iter(haystack)
    return all(token in iterator for token in needle)


def _contains_run(haystack: tuple[str, ...], needle: tuple[str, ...]) -> bool:
    """True when ``needle`` appears as a contiguous run inside ``haystack``."""
    size = len(needle)
    if size == 0:
        return True
    return any(haystack[index : index + size] == needle for index in range(len(haystack) - size + 1))


def _name_covers(candidate: tuple[str, ...], name: tuple[str, ...]) -> bool:
    """True when one token sequence contains the other, in order."""
    return _is_subsequence(candidate, name) or _is_subsequence(name, candidate)


def title_entity_coverage(
    title: str,
    entities: Iterable[str],
    facts: dict | None = None,
    *,
    known: Iterable[str] | None = None,
) -> list[str]:
    """Name phrases from ``title`` that ``entities`` does not cover.

    Rule: an article always names the main game or product from the headline and
    every named character or product in the title as entities. A phrase is
    checked when it is a known name or appears in the facts sheet, and phrases
    that carry a number are only checked when they are known names (so a topical
    phrase like "Year 1 DLC" is not demanded as an entity).
    """
    known_names = list(known) if known is not None else list(load_known_names())
    known_tokens = [_entity_tokens(name) for name in known_names]
    entity_tokens = [_entity_tokens(name) for name in entities if str(name).strip()]
    # Each claim and value on its own: joined, a claim ending "... in December"
    # and the next starting "PlayStation Plus ..." made "December PlayStation
    # Plus" look like a name the sheet states (seo.canonicalize_entities, which
    # checks the same text, then dropped it and the gate could never pass).
    facts_parts = [
        tokens
        for claim in (facts or {}).get("claims") or []
        for tokens in (_entity_tokens(str(claim.get("claim", ""))), _entity_tokens(str(claim.get("value", ""))))
        if tokens
    ]
    missing: list[str] = []
    for phrase in story_phrases(title):
        tokens = _entity_tokens(phrase)
        if not tokens or not any(token.isalpha() for token in tokens):
            continue
        is_known = any(_name_covers(tokens, known_name) for known_name in known_tokens)
        in_facts = any(_contains_run(part, tokens) for part in facts_parts)
        if not (is_known or in_facts):
            continue
        if any(token.isdigit() for token in tokens) and not is_known:
            continue
        if not any(_name_covers(tokens, name) for name in entity_tokens):
            missing.append(phrase)
    return missing


def _empty_sections(body: str) -> list[str]:
    """Heading text of every section that has no body words before the next one."""
    empty: list[str] = []
    current: str | None = None
    words = 0

    def flush() -> None:
        if current is not None and words == 0:
            empty.append(current)

    for line in (body or "").splitlines():
        match = re.match(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", line)
        if match:
            flush()
            current = match.group(1)
            words = 0
        elif current is not None:
            words += len(_WORD_RE.findall(line))
    flush()
    return empty


# --- draft-quality gate helpers ----------------------------------------------


def _fact_occurrences(text: str, name_numbers: set[str]) -> list[tuple[str, str]]:
    """Every date and number fact in ``text`` as ``(key, surface)``, in the order found."""
    found: list[tuple[str, str]] = []
    masked = text or ""
    for pattern, key_fn in _DATE_SPECS:
        for match in list(pattern.finditer(masked)):
            found.append((key_fn(match), " ".join(match.group(0).split())))
        masked = pattern.sub(lambda _match: " " * len(_match.group(0)), masked)
    for match in _NUMBER_TOKEN_RE.finditer(masked):
        key = match.group(0).replace(",", "")
        # Judge a year on the raw text: "1,999" is a price, "1999" a year.
        if _YEAR_RE.match(match.group(0)) or key in name_numbers:
            continue
        found.append((key, match.group(0)))
    return found


def _name_numbers(name_text: str) -> set[str]:
    return {match.group(0).replace(",", "") for match in _NUMBER_TOKEN_RE.finditer(name_text or "")}


def repeated_fact_tokens(
    body: str, max_repeat: int = 2, *, name_text: str = ""
) -> list[str]:
    """Failure messages for date/number tokens that occur more than ``max_repeat`` times.

    A token is a calendar date ("October 13", "13 October", "2026-10-13") or a
    number of three or more digits ("1,299"). Stating the same fact three
    times is repetition, not emphasis.

    What does not count as a repeated fact: the year of a full date (three
    different dates in 2026 are three dates), a bare calendar year, and a
    number that is part of the story's own name. ``name_text`` is the title and
    entity names; "5090" in "GeForce RTX 5090" names the product and appears in
    every sentence about it.
    """
    counts: dict[str, int] = {}
    surface: dict[str, str] = {}
    for key, shown in _fact_occurrences(body or "", _name_numbers(name_text)):
        counts[key] = counts.get(key, 0) + 1
        surface.setdefault(key, shown)
    return [
        f"repeated fact: {surface[key]}"
        for key in sorted(counts, key=lambda item: surface[item])
        if counts[key] > max_repeat
    ]


def repeated_fact_sentences(body: str, max_repeat: int = 2, *, name_text: str = "") -> list[dict]:
    """The sentences that state a date or number once it has already been given ``max_repeat`` times.

    Same counting as :func:`repeated_fact_tokens`; returns ``{"sentence", "fact"}``
    for each sentence that pushes a fact over the limit, so a repair can cut them.
    """
    numbers = _name_numbers(name_text)
    seen: dict[str, int] = {}
    flagged: list[dict] = []
    for sentence in _sentences(body):
        over = []
        for key, shown in _fact_occurrences(sentence, numbers):
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > max_repeat:
                over.append(shown)
        if over:
            flagged.append({"sentence": sentence, "fact": over[0]})
    return flagged


def _content_words(text: str) -> set[str]:
    """Lowercased word tokens that are not stopwords."""
    return {
        word for word in _WORD_RE.findall(str(text or "").lower())
        if word not in _CONTENT_STOPWORDS
    }


def near_duplicate_sentence_failures(body: str, threshold: float = 0.7) -> list[str]:
    """Failure messages for sentence pairs with a high content-word Jaccard overlap."""
    sentences = _sentences(body)
    contents = [_content_words(sentence) for sentence in sentences]
    failures: list[str] = []
    for first in range(len(sentences)):
        for second in range(first + 1, len(sentences)):
            left, right = contents[first], contents[second]
            if not left or not right:
                continue
            overlap = len(left & right) / len(left | right)
            if overlap >= threshold and not any("near-duplicate" in f for f in failures):
                failures.append(
                    f"near-duplicate sentences: {sentences[first]!r} and {sentences[second]!r}"
                )
    return failures


def near_duplicate_sentences(body: str, threshold: float = 0.7) -> list[dict]:
    """Each sentence that restates an earlier one, as ``{"sentence", "earlier"}``.

    Same content-word overlap as :func:`near_duplicate_sentence_failures`, but
    every later sentence is returned (once) so a repair can delete it.
    """
    sentences = _sentences(body)
    contents = [_content_words(sentence) for sentence in sentences]
    flagged: list[dict] = []
    for second in range(1, len(sentences)):
        for first in range(second):
            left, right = contents[first], contents[second]
            if left and right and len(left & right) / len(left | right) >= threshold:
                flagged.append({"sentence": sentences[second], "earlier": sentences[first]})
                break
    return flagged


def dangling_reference_failures(body: str) -> list[str]:
    """Failure messages for anaphoric openers with no stated noun to refer back to."""
    failures: list[str] = []
    text = _FENCE_BLOCK_RE.sub(" ", body or "")
    nouns = dict(ANAPHORIC_OPENERS)
    for block in re.split(r"\n\s*\n", text):
        if not block.strip():
            continue
        sentences = _sentences(block)
        for index, sentence in enumerate(sentences):
            cleaned = re.sub(r"^[^\w]+", "", sentence).lower()
            opener = next(
                (
                    candidate
                    for candidate, _noun in ANAPHORIC_OPENERS
                    if cleaned.startswith(candidate)
                    and (
                        len(cleaned) == len(candidate)
                        or not cleaned[len(candidate)].isalnum()
                    )
                ),
                None,
            )
            if opener is None:
                continue
            if index == 0:
                failures.append(
                    f"dangling reference: a paragraph starts with the anaphoric opener {opener!r}"
                )
                continue
            previous = sentences[index - 1].lower()
            required = (nouns[opener],) if nouns[opener] else REFERENCE_NOUNS
            if not any(re.search(rf"\b{word}s?\b", previous) for word in required):
                failures.append(
                    f"dangling reference: {sentence!r} begins with {opener!r} but the "
                    f"previous sentence in the paragraph never mentions "
                    f"{nouns[opener] or 'what it refers to'}"
                )
    return failures


def _name_key(word: str) -> str:
    """Folded name token with possessives and punctuation stripped."""
    key = _fold(word).strip("''\u2019.,")
    return re.sub(r"'s$", "", key)


def circular_attribution_failures(body: str) -> list[str]:
    """Failure messages for ``<Name> said that <Name>`` self-attribution."""
    failures: list[str] = []
    text = body or ""
    for match in _CIRCULAR_VERB_RE.finditer(text):
        prefix = text[: match.start()]
        sentence_start = max(prefix.rfind(char) for char in ".!?\n")
        before = _CIRCULAR_NAME_BEFORE_RE.search(prefix[sentence_start + 1:])
        if not before:
            continue
        before_words = before.group(1).split()
        if not before_words[0][:1].isupper():
            continue
        tail = text[match.end():]
        sentence_end = len(tail)
        for index, char in enumerate(tail):
            if char in ".!?\n":
                sentence_end = index
                break
        after_words = _WORD_RE.findall(tail[:sentence_end])[: len(before_words)]
        if len(after_words) < len(before_words):
            continue
        if [_name_key(word) for word in before_words] == [
            _name_key(word) for word in after_words
        ]:
            failures.append(
                f"circular attribution: {' '.join(before_words)} {match.group(1).lower()} "
                f"that {' '.join(after_words)}"
            )
    return failures


def _h2_sections(body: str) -> list[tuple[str, str]]:
    """(heading, text) per ``##`` section; H3 subsections stay inside their H2."""
    sections: list[tuple[str, str]] = []
    heading: str | None = None
    lines: list[str] = []
    in_fence = False
    for line in (body or "").splitlines():
        if re.match(r"^\s*```", line):
            in_fence = not in_fence
        if not in_fence:
            match = re.match(r"^\s{0,3}##\s+(.+?)\s*$", line)
            if match:
                if heading is not None:
                    sections.append((heading, "\n".join(lines)))
                heading, lines = match.group(1), []
                continue
        if heading is not None:
            lines.append(line)
    if heading is not None:
        sections.append((heading, "\n".join(lines)))
    return sections


def thin_section_failures(
    body: str, *, min_sentences: int = 2, min_words: int = 40
) -> list[str]:
    """Failure messages for H2 sections that say too little to earn their heading."""
    failures: list[str] = []
    for heading, text in _h2_sections(body):
        words = _count_words(text)
        sentences = _sentences(text)
        if len(sentences) < min_sentences or words < min_words:
            failures.append(
                f"thin section: {heading} (needs at least {min_sentences} sentences "
                f"and {min_words} words; has {len(sentences)} and {words})"
            )
    return failures


def repetitive_opener_sentences(body: str, max_same: int = 3) -> list[dict]:
    """The sentences past ``max_same`` that open with the same name, in order.

    The first ``max_same`` sentences opening with a name stay; each later one is
    returned as ``{"sentence", "name"}`` so the gate repair can rewrite just those.
    """
    counts: dict[str, int] = {}
    extra: list[dict] = []
    for sentence in _sentences(body):
        match = _OUTLET_OPENER_RE.match(sentence)
        if not match:
            continue
        name = " ".join(match.group(1).split())
        key = name.lower()
        counts[key] = counts.get(key, 0) + 1
        if counts[key] > max_same:
            extra.append({"sentence": sentence, "name": name})
    return extra


def repetitive_opener_failures(body: str, max_same: int = 3) -> list[str]:
    """Failure messages for one outlet name opening too many sentences."""
    counts: dict[str, int] = {}
    surface: dict[str, str] = {}
    for sentence in _sentences(body):
        match = _OUTLET_OPENER_RE.match(sentence)
        if not match:
            continue
        name = " ".join(match.group(1).split())
        key = name.lower()
        counts[key] = counts.get(key, 0) + 1
        surface.setdefault(key, name)
    return [
        f"repetitive sentence openers: {surface[key]} opens {counts[key]} sentences "
        f"(max {max_same})"
        for key in sorted(counts, key=lambda item: surface[item])
        if counts[key] > max_same
    ]


def _plain_quotes(text: str) -> str:
    """``text`` with curly apostrophes made straight (so "Tom\u2019s Hardware" matches)."""
    return str(text or "").replace("\u2019", "'").replace("\u2018", "'")


def _outlet_regex(name: str) -> re.Pattern:
    """Whole-name, case-insensitive match (so "Eurogamer's" matches, "Eurogamers" does not)."""
    return re.compile(rf"(?<![\w-]){re.escape(_plain_quotes(name))}(?![\w-])", re.IGNORECASE)


def _names_in(text: str, names: list[str]) -> list[str]:
    """The ``names`` that ``text`` writes as a name, not as a lowercase common word.

    An all-lowercase match ("polygon count") is a noun, not the outlet Polygon.
    """
    plain = _plain_quotes(text)
    return [
        name
        for name in names
        if any(match.group(0) != match.group(0).lower() for match in _outlet_regex(name).finditer(plain))
    ]


def _source_outlet_names(facts: dict | None) -> list[str]:
    """Outlet names of the sheet's sources that the story itself does not mention.

    The site states facts in its own voice and lists the outlets once, in the
    front matter ``sources``. An outlet whose name also appears in a claim or is
    one of the story's entities (a story about that outlet, or a speaker's own
    words naming it) is left out, so a legitimate mention is never flagged.
    """
    facts = facts if isinstance(facts, dict) else {}
    coherence = facts.get("coherence") if isinstance(facts.get("coherence"), dict) else {}
    entities = [
        str(entity)
        for key in ("canonical_entities", "primary_entities")
        for entity in coherence.get(key) or []
    ]
    story_text = _plain_quotes(" ".join([
        *(
            str(claim.get(field) or "")
            for claim in facts.get("claims") or []
            if isinstance(claim, dict)
            for field in ("claim", "value", "origin", "affiliation")
        ),
        *entities,
        # A trusted outlet's own interview or testing is credited to it by name.
        *(
            [str(((facts.get("confirmation") or {}).get("trusted_outlet") or {}).get("outlet") or "")]
            if isinstance(facts.get("confirmation"), dict)
            and facts["confirmation"].get("rule") == "trusted-outlet"
            else []
        ),
    ]))
    names: list[str] = []
    for source in facts.get("sources") or []:
        if not isinstance(source, dict):
            continue
        name = str(source.get("source_name") or source.get("name") or "").strip()
        if name and name not in names and not _outlet_regex(name).search(story_text):
            names.append(name)
    return names


_SOURCE_LINK_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\[")


def outlets_named(text: str, facts: dict | None) -> list[str]:
    """The source outlets ``text`` names (outlets a claim itself mentions are ignored)."""
    return _names_in(text, _source_outlet_names(facts))


def outlet_mentions(body: str, facts: dict | None) -> list[dict]:
    """The body sentences that name a source outlet: ``{"sentence", "outlets"}``."""
    names = _source_outlet_names(facts)
    if not names:
        return []
    mentions: list[dict] = []
    for sentence in _sentences(body):
        # Headings, and a body Sources link list (rejected on its own elsewhere).
        if sentence.lstrip().startswith("#") or _SOURCE_LINK_BULLET_RE.match(sentence):
            continue
        found = _names_in(sentence, names)
        if found:
            mentions.append({"sentence": sentence, "outlets": found})
    return mentions


def outlet_name_failures(title: str, description: str, body: str, facts: dict | None) -> list[str]:
    """Failure messages for outlet names in the title, description or body."""
    failures: list[str] = []
    for label, text in (("title", title), ("description", description)):
        found = outlets_named(text, facts)
        if found:
            failures.append(f"{label} names a source outlet ({', '.join(map(repr, found))}): {text!r}")
    for mention in outlet_mentions(body, facts):
        failures.append(
            f"body names a source outlet ({', '.join(map(repr, mention['outlets']))}); "
            f"outlets belong only in the front matter sources: {mention['sentence']!r}"
        )
    return failures


def _mention_tokens(name: str) -> tuple[str, ...]:
    """Entity tokens for mention matching, with possessive "'s" parts dropped."""
    return tuple(token for token in _entity_tokens(name) if token != "s")


#: Headline words the extraction can take for a name; no article lists them as an entity.
_CATEGORY_WORDS = frozenset({"game", "games", "gaming"})


def entity_mention_failures(
    title: str,
    entities: Iterable[str],
    body: str,
    facts: dict | None = None,
) -> list[str]:
    """Failure messages for entities the article never names.

    Every front-matter entity must occur in the body or the title (normalised
    for case, accents and possessives), and the story's top primary entity --
    the first canonical entity of the facts sheet -- must be among them *when the
    title or body names it*: an entity the article never mentions (a headline
    word the extraction took for a name) cannot be listed, and no list could
    satisfy both rules.
    """
    failures: list[str] = []
    names = [str(entity).strip() for entity in entities or [] if str(entity).strip()]
    text_tokens = _mention_tokens(f"{title}\n{body}")
    for name in names:
        tokens = _mention_tokens(name)
        if tokens and not _contains_run(text_tokens, tokens):
            failures.append(f"entity not mentioned in the body or title: {name!r}")
    canonical = [
        str(entity)
        for entity in ((facts or {}).get("coherence") or {}).get("canonical_entities") or []
        if str(entity).strip()
    ]
    if canonical:
        top = canonical[0].strip()
        top_tokens = _mention_tokens(top)
        if (
            top_tokens
            and top.lower() not in _CATEGORY_WORDS  # "Pre-Releases Game on Roblox" names no game
            and _contains_run(text_tokens, top_tokens)
            and not any(_name_covers(_mention_tokens(name), top_tokens) for name in names)
        ):
            failures.append(
                f"top primary entity {top!r} is missing from the front matter entities"
            )
    return failures


# --- external checks (injectable) --------------------------------------------


def default_link_checker(url: str, *, timeout: int = LINK_TIMEOUT_SECONDS) -> int | str:
    """Return the HTTP status for ``url``, or 'timeout'/'error' on failure."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except TimeoutError:
        return "timeout"
    except Exception:  # noqa: BLE001 - network problems are warnings, not crashes
        return "error"


def default_site_checks(
    article: str,
    slug: str,
    *,
    checks_dir: str | Path | None = None,
    articles_dir: str | Path | None = None,
    node: str = "node",
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[bool, str]:
    """Run ``checks/check-articles.mjs`` against the single article.

    The published articles are passed along as link targets only: checked alone, every
    internal link read as "links to a missing article" (2026-12-17 to 2026-12-26).
    """
    published = Path(articles_dir) if articles_dir else DEFAULT_ARTICLES_DIR
    checks_dir = Path(checks_dir) if checks_dir else DEFAULT_CHECKS_DIR
    module = checks_dir / "check-articles.mjs"
    if not module.is_file():
        return False, f"site check runner not found: {module}"
    workdir = Path(tempfile.mkdtemp(prefix="gx-gate-"))
    try:
        (workdir / f"{slug}.md").write_text(article, encoding="utf-8")
        script = (
            f"const m = await import({json.dumps(module.as_uri())});"
            f"await m.run({json.dumps(str(workdir))}, {json.dumps(str(published) if published.is_dir() else None)});"
        )
        try:
            proc = runner(
                [node, "--input-type=module", "-e", script],
                capture_output=True, text=True,
                encoding="utf-8", errors="replace",
            )
        except FileNotFoundError:
            return False, f"node executable not found: {node}"
        output = (proc.stdout or "") + (proc.stderr or "")
        return proc.returncode == 0, output.strip()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _body_overlap(first: str, second: str) -> float:
    """Content-word Jaccard of two article bodies (0 when either has no content words)."""
    a, b = _content_words(first), _content_words(second)
    return len(a & b) / len(a | b) if a and b else 0.0


def load_existing_articles(articles_dir: str | Path | None = None) -> list[dict]:
    directory = Path(articles_dir) if articles_dir else DEFAULT_ARTICLES_DIR
    if not directory.is_dir():
        return []
    records: list[dict] = []
    for path in sorted(directory.glob("*.md")):
        front, article_body = parse_front_matter(path.read_text(encoding="utf-8"))
        records.append(
            {
                "slug": path.stem,
                "body": article_body,
                "title": str(front.get("title") or ""),
                "entities": [str(e) for e in front.get("entities") or []],
                "pubDate": front.get("pubDate"),
            }
        )
    return records


# --- the gates ---------------------------------------------------------------


def run_gates(
    article: str,
    *,
    slug: str,
    facts: dict,
    cluster_id: str,
    gathered: dict | None = None,
    verify_report: dict | None = None,
    run_state: Any = None,
    config: dict | None = None,
    articles_dir: str | Path | None = None,
    page_template: str | Path | None = None,
    public_dir: str | Path | None = None,
    now: dt.datetime | None = None,
    link_checker: Callable[[str], int | str] | None = None,
    site_checks: Callable[[str, str], tuple[bool, str]] | None = None,
    existing_articles: list[dict] | None = None,
) -> GateResult:
    """Run every publish gate and return the aggregate verdict."""
    config = config if config is not None else load_gates_config()
    now = now or dt.datetime.now(dt.timezone.utc)
    link_checker = link_checker or default_link_checker
    if site_checks is None:
        site_checks = lambda text, s: default_site_checks(text, s, articles_dir=articles_dir)  # noqa: E731
    if existing_articles is None:
        existing_articles = load_existing_articles(articles_dir)

    front, body = parse_front_matter(article)
    result = GateResult(passed=True)

    def record(name: str, failures: list[str], warnings: list[str] | None = None, details: dict | None = None) -> None:
        warnings = warnings or []
        result.checks[name] = {"ok": not failures, "failures": failures, "warnings": warnings, **(details or {})}
        result.failures.extend(failures)
        result.warnings.extend(warnings)

    title = str(front.get("title") or "")
    description = str(front.get("description") or "")
    sources = front.get("sources") if isinstance(front.get("sources"), list) else []
    images = front.get("image")
    image_alt = front.get("imageAlt")

    # 1. schema and lengths
    schema_failures: list[str] = []
    if not title.strip():
        schema_failures.append("missing title")
    elif len(title) > config["max_title"]:
        schema_failures.append(f"title is {len(title)} characters (max {config['max_title']})")
    if not description.strip():
        schema_failures.append("missing description")
    elif not (config["min_description"] <= len(description) <= config["max_description"]):
        schema_failures.append(
            f"description is {len(description)} characters (must be {config['min_description']}-{config['max_description']})"
        )
    if str(front.get("category") or "") not in ALLOWED_CATEGORIES:
        schema_failures.append(f"category must be one of {', '.join(ALLOWED_CATEGORIES)}: {front.get('category')!r}")
    for key in ("tags", "entities"):
        if not isinstance(front.get(key), list) or not front.get(key):
            schema_failures.append(f"{key} must be a non-empty list")
    if images and not (isinstance(image_alt, str) and image_alt.strip()):
        schema_failures.append("image is set without imageAlt")
    record("schema", schema_failures)

    # 2. structure
    structure_failures: list[str] = []
    words = _count_words(body)
    if words < config["min_words"]:
        structure_failures.append(f"body has {words} words (min {config['min_words']})")
    headings = _headings(body)
    h1 = sum(1 for level, _ in headings if level == 1)
    if h1 > 1:
        structure_failures.append(f"body has {h1} H1 headings (max 1)")
    previous = 1
    for level, text in headings:
        if level > previous + 1:
            structure_failures.append(f"heading levels skip: h{previous} -> h{level} at {text!r}")
            break
        previous = level
    if _SOURCES_HEADING_RE.search(body):
        structure_failures.append("body must not repeat a Sources section; the page renders front-matter sources")
    record("structure", structure_failures, details={"words": words, "headings": len(headings), "h1": h1})

    # 2a. leak guard: the repair prompt's facts sheet (heading, F1 ids, JSON
    # keys, raw JSON) must never appear in the body.
    leak_failures = find_leaks(body)
    record("leak", leak_failures)

    # 3. sources
    sources_failures: list[str] = []
    urls = [str(source.get("url") or "") for source in sources if isinstance(source, dict)]
    if len(sources) < config["min_sources"]:
        sources_failures.append(f"has {len(sources)} source(s) (min {config['min_sources']})")
    invalid = [url for url in urls if not _is_http_url(url)]
    if invalid:
        sources_failures.append(f"sources must be http(s) URLs: {invalid}")
    if len(set(urls)) != len(urls):
        sources_failures.append("sources must be distinct")
    facts_urls = {_normalize(str(source.get("link") or "")) for source in (facts.get("sources") or [])}
    unknown = [url for url in urls if url and _normalize(url) not in facts_urls]
    if unknown:
        sources_failures.append(f"sources not present in the facts sheet: {unknown}")
    template_path = Path(page_template) if page_template else DEFAULT_PAGE_TEMPLATE
    try:
        template_text = template_path.read_text(encoding="utf-8")
    except OSError:
        template_text = ""
    if "sources" not in template_text or "map" not in template_text:
        sources_failures.append(f"news page template does not render sources: {template_path}")
    record("sources", sources_failures, details={"count": len(sources)})

    # 4. text overlap
    overlap_cfg = config["overlap"]
    source_texts = gathered_texts(gathered)
    ratio = overlap_ratio(body, source_texts, overlap_cfg["ngram"])
    overlap_failures: list[str] = []
    if ratio > overlap_cfg["max_ratio"]:
        overlap_failures.append(
            f"article reuses {ratio:.0%} of source {overlap_cfg['ngram']}-grams (max {overlap_cfg['max_ratio']:.0%})"
        )
    record("overlap", overlap_failures, details={"ratio": round(ratio, 4)})

    # 5. banned phrases
    banned_failures: list[str] = []
    # What a reader sees: a Markdown link keeps its text and loses its address, so an internal
    # link to "/news/nioh-3-and-complete-edition-..." does not put the word "complete" in the body.
    haystack = reader_text(f"{title}\n{description}\n{body}").lower()
    for phrase in config["banned_phrases"]:
        if phrase and phrase in haystack:
            banned_failures.append(f"banned filler phrase: {phrase!r}")
    record("banned_phrases", banned_failures, details={"found": len(banned_failures)})

    # 5a. relative time (rule: write calendar dates, never words that expire)
    relative_failures: list[str] = []
    for label, text in (("title", title), ("description", description), ("body", body)):
        hits = _phrase_hits(text, config["relative_time_phrases"])
        if hits:
            relative_failures.append(f"{label} uses relative-time wording that will expire: {hits}")
    record("relative_time", relative_failures)

    # 5b. attribution (rule: statements go to the speaker the sheet names, and
    # no contrast is invented)
    attribution_failures: list[str] = []
    facts_text = _facts_claim_text(facts).lower()
    body_lower = body.lower()
    for phrase in config["contrast_phrases"]:
        if phrase and phrase in body_lower and phrase not in facts_text:
            attribution_failures.append(f"body uses a contrast phrase no fact states: {phrase!r}")
    speakers = sorted({
        str(claim.get("origin") or "").strip()
        for claim in facts.get("claims") or []
        if claim.get("kind") == "statement" and _claim_person_speaker(claim)
    })
    if speakers:
        body_sentences = _sentences(body)
        for phrase in config["generic_attribution_phrases"]:
            if not phrase or phrase in facts_text:
                continue
            if any(_generic_phrase_used_as_speaker(sentence, phrase) for sentence in body_sentences):
                attribution_failures.append(
                    f"body attributes a statement to a group ({phrase!r}); the sheet names {speakers}"
                )
    record("attribution", attribution_failures)

    # 5b2. an opinion belongs to the party that voiced it, not to whoever the
    # writer finds nearby.
    opinion_failures = _opinion_origin_failures(body, facts)
    record("opinion_attribution", opinion_failures)

    # 5c. limited-time offers need a date the sheet states. The date may sit in
    # the offer's own sentence or anywhere else in the body (a deals story states
    # the window once, not in every deal line); elsewhere only a month or ISO
    # date counts, since a bare year is in nearly every story.
    offer_failures: list[str] = []
    story_has_offer_date = _has_fact_calendar_date(body, facts_text)
    for sentence in _sentences(body):
        lowered = sentence.lower()
        offer = next((p for p in config["offer_phrases"] if p and _offer_in(lowered, p)), None)
        if not offer:
            continue
        date = _date_token(sentence)
        if (not date or date.lower() not in facts_text) and not story_has_offer_date:
            offer_failures.append(
                f"body offers {offer!r} without a date range or start date from the facts sheet: {sentence!r}"
            )
    record("time_limited_offers", offer_failures)

    # 5d. sections earn their place
    section_failures: list[str] = []
    filler = "no other details are confirmed"
    if filler in body_lower:
        section_failures.append(f"body writes filler instead of omitting the section: {filler!r}")
    for heading in _empty_sections(body):
        section_failures.append(f"section {heading!r} has no content; omit it instead")
    record("sections", section_failures)

    # 5e. entities name the headline's game/product and characters
    entity_failures: list[str] = []
    missing_entities = title_entity_coverage(
        title, front.get("entities") or [], facts,
    )
    if missing_entities:
        entity_failures.append(
            f"entities must include the main game or product and every named character "
            f"or product in the title: {missing_entities}"
        )
    record("entities", entity_failures, details={"missing": missing_entities})

    # 5f. no "full"/"complete" hype unless a fact states it
    completeness_failures: list[str] = []
    for word in config["completeness_words"]:
        if not word:
            continue
        if re.search(rf"\b{re.escape(word)}\b", haystack) and not re.search(
            rf"\b{re.escape(word)}\b", facts_text
        ):
            completeness_failures.append(f"body adds the word {word!r} that no fact states")
    record("completeness", completeness_failures)

    # 5g. one fact, one mention: no date or number repeated past the limit
    repetition_failures: list[str] = []
    if config.get("check_repeated_facts", DEFAULT_GATES["check_repeated_facts"]):
        repetition_failures = repeated_fact_tokens(
            body,
            config["max_repeat_tokens"],
            name_text=" ".join([title, *[str(e) for e in front.get("entities") or []]]),
        )
    record("repeated_facts", repetition_failures)

    # 5h. near-duplicate sentences: the same fact rewritten as a second sentence
    near_sentence_failures: list[str] = []
    if config.get("check_near_duplicate_sentences", DEFAULT_GATES["check_near_duplicate_sentences"]):
        near_sentence_failures = near_duplicate_sentence_failures(
            body,
            threshold=config.get(
                "near_duplicate_threshold", DEFAULT_GATES["near_duplicate_threshold"]
            ),
        )
    record("near_duplicate_sentences", near_sentence_failures)

    # 5i. dangling references: an anaphoric opener needs the sentence before it
    # to name what "this" refers to, and never opens a paragraph
    dangling_failures: list[str] = []
    if config.get("check_dangling_references", DEFAULT_GATES["check_dangling_references"]):
        dangling_failures = dangling_reference_failures(body)
    record("dangling_references", dangling_failures)

    # 5j. circular attribution: "<Name> said that <Name>" cites itself
    circular_failures: list[str] = []
    if config.get("check_circular_attribution", DEFAULT_GATES["check_circular_attribution"]):
        circular_failures = circular_attribution_failures(body)
    record("circular_attribution", circular_failures)

    # 5k. thin sections: every H2 earns its heading with two sentences and 40 words
    thin_failures: list[str] = []
    if config.get("check_thin_sections", DEFAULT_GATES["check_thin_sections"]):
        thin_failures = thin_section_failures(body, min_sentences=2, min_words=40)
    record("thin_sections", thin_failures)

    # 5l. opener variety: no outlet name opens more than the allowed sentences
    opener_failures: list[str] = []
    if config.get("check_opener_variety", DEFAULT_GATES["check_opener_variety"]):
        opener_failures = repetitive_opener_failures(body, config["max_same_opener"])
    record("sentence_openers", opener_failures)

    # 5l-2. voice: outlet names appear only in the front matter sources
    outlet_failures: list[str] = []
    if config.get("check_outlet_names", DEFAULT_GATES["check_outlet_names"]):
        outlet_failures = outlet_name_failures(
            title, str(front.get("description") or ""), body, facts,
        )
    record("outlet_names", outlet_failures)

    # 5m. entities appear in the article, and the top primary entity is listed
    mention_failures: list[str] = []
    if config.get("check_entity_mentions", DEFAULT_GATES["check_entity_mentions"]):
        mention_failures = entity_mention_failures(
            title, front.get("entities") or [], body, facts,
        )
    record("entity_mentions", mention_failures)

    # 5n. a hero image, when the article has one: our own file, described, credited and licensed
    hero_problems: list[str] = []
    if config.get("check_hero", DEFAULT_GATES["check_hero"]):
        hero_problems = images_stage.hero_failures(front.get("hero"), public_dir)
    record("hero", hero_problems)

    # 6. duplicates and near-duplicates
    duplicate_failures: list[str] = []
    near_cfg = config["near_duplicate"]
    window = dt.timedelta(days=near_cfg["window_days"])
    self_entities = {str(e).lower() for e in front.get("entities") or []}
    for record_entry in existing_articles:
        other_slug = str(record_entry.get("slug") or "")
        other_title = str(record_entry.get("title") or "")
        if other_slug.lower() == slug.lower():
            duplicate_failures.append(f"duplicate slug: {other_slug}")
            continue
        if other_title.strip().lower() and other_title.strip().lower() == title.strip().lower():
            duplicate_failures.append(f"duplicate title: {other_slug}")
            continue
        published = _parse_time(record_entry.get("pubDate"))
        if published is None or not (dt.timedelta(0) <= now - published <= window):
            continue
        sim = similarity(title, other_title)
        shared = self_entities & {str(e).lower() for e in record_entry.get("entities") or []}
        # A title that is only half alike and a shared entity (often the game itself) also match a different
        # angle on the same game, so that band needs the bodies to overlap too. A record without a body keeps
        # the title-and-entity rule.
        other_body = record_entry.get("body")
        same_story = other_body is None or _body_overlap(body, str(other_body)) >= near_cfg["shared_entity_body_overlap"]
        if sim >= near_cfg["title_similarity"] or (shared and sim >= 0.5 and same_story):
            duplicate_failures.append(f"near-duplicate of {other_slug} (title similarity {sim:.2f})")
    record("duplicates", duplicate_failures)

    # 7. internal links resolve
    existing_slugs = {str(entry.get("slug") or "").lower() for entry in existing_articles}
    existing_slugs.add(slug.lower())
    link_failures: list[str] = []
    for target in _internal_slugs(body):
        if target.lower() not in existing_slugs:
            link_failures.append(f"internal link does not resolve: /news/{target}")
    record("internal_links", link_failures)

    # 8. source link resolution
    source_link_failures: list[str] = []
    source_link_warnings: list[str] = []
    for url in urls:
        if not _is_http_url(url):
            continue
        status = link_checker(url)
        if isinstance(status, int) and 200 <= status < 400:
            continue
        if isinstance(status, int) and status in (404, 410):
            source_link_failures.append(f"source URL returns {status}: {url}")
        else:
            source_link_warnings.append(f"source URL could not be confirmed ({status}): {url}")
    record("source_links", source_link_failures, source_link_warnings)

    # 9. verify report
    verify_failures: list[str] = []
    if verify_report is None:
        verify_failures.append("missing verify report")
    elif not verify_report.get("passed"):
        verify_failures.append("verify report did not pass")
    record("verify_report", verify_failures)

    # 10. writer/verifier families differ
    family_failures: list[str] = []
    writer_family = getattr(run_state, "writer_family", None)
    verifier_family = getattr(run_state, "verifier_family", None)
    if not writer_family or not verifier_family:
        family_failures.append("writer and verifier families must both be recorded")
    elif writer_family == verifier_family:
        family_failures.append(f"writer and verifier share family {writer_family!r}")
    record("model_families", family_failures)

    # 11. repo site checks
    ok, output = site_checks(article, slug)
    record("site_checks", [] if ok else [f"check-articles failed: {output}"], details={"output": output})

    result.passed = not result.failures
    if result.passed:
        logger.info("gates passed: slug=%s (%d warning(s))", slug, len(result.warnings))
    else:
        logger.warning("gates failed: slug=%s %s", slug, result.failures)
    return result


def _normalize(url: str) -> str:
    return url.strip().rstrip("/").lower()


__all__ = [
    "ALLOWED_CATEGORIES",
    "ANAPHORIC_OPENERS",
    "DEFAULT_CONTENT_LIMITS",
    "DEFAULT_GATES",
    "DEFAULT_RULES",
    "GateResult",
    "LEAK_PATTERNS",
    "REFERENCE_NOUNS",
    "circular_attribution_failures",
    "dangling_reference_failures",
    "default_link_checker",
    "default_site_checks",
    "entity_mention_failures",
    "find_leaks",
    "load_content_limits",
    "load_content_rules",
    "load_existing_articles",
    "load_gates_config",
    "near_duplicate_sentence_failures",
    "overlap_ratio",
    "parse_front_matter",
    "repeated_fact_tokens",
    "repetitive_opener_failures",
    "run_gates",
    "thin_section_failures",
    "title_entity_coverage",
]
