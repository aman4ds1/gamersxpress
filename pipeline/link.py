"""Internal linking stage: connect articles by entity, alias and title keyword.

The index at ``data/link-index.json`` maps every article to its canonical
entities and notable title keywords. :func:`add_links` inserts a small number of
inline Markdown links into a body:

* first mention only, and each target article at most once;
* never inside headings, code fences, existing links or bare URLs;
* never inside a Sources section, and no Sources section is ever added (the
  front matter ``sources`` field is the only source list);
* never a self-link, and only to articles published at least a day ago;
* at most 5 links, and no link at all when nothing matches;
* never on a blocked term (``data/link-blocklist.json``: platforms, stores,
  platform holders and everyday words such as "PC", "Switch", "game", "update"),
  nor on an entity that many articles share (``HUB_MIN_ARTICLES``): such a link
  points readers at one arbitrary story and costs ranking;
* a title keyword links only when it is a word of one of the target article's
  own linkable entities;
* an internal link already in the draft whose text is blocked, or whose target's
  headline does not name it, is turned back into plain text.

``npm run check`` (checks/check-articles.mjs) fails on any internal link that
breaks the blocklist or names nothing in its target's headline, so a bad link
can never reach the live site.

:func:`select_related` picks up to 3 related articles by shared entity and
category for the front matter or a component prop.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INDEX_PATH = PROJECT_ROOT / "data" / "link-index.json"
BLOCKLIST_PATH = PROJECT_ROOT / "data" / "link-blocklist.json"

MAX_LINKS = 5
RELATED_LIMIT = 3
MIN_AGE = dt.timedelta(days=1)
#: An entity listed by this many articles is a broad subject (a platform, a big publisher), not one story's topic.
HUB_MIN_ARTICLES = 4

logger = logging.getLogger("gamersxpress.pipeline.link")

_FRONT_MATTER_RE = re.compile(r"^(---\r?\n.*?\r?\n---\r?\n?)(.*)$", re.DOTALL)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s")
_SOURCES_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+sources\s*$", re.IGNORECASE)
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_LINK_SPAN_RE = re.compile(r"!?\[[^\]]*\]\([^)]*\)")
_URL_RE = re.compile(r"https?://\S+")
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['-][A-Za-z0-9]+)*")

_STOPWORDS = frozenset(
    {
        "about", "after", "again", "against", "along", "also", "among", "another",
        "because", "been", "before", "being", "between", "both", "could", "does",
        "doing", "done", "down", "during", "each", "every", "from", "gets", "goes",
        "have", "having", "here", "into", "just", "like", "made", "make", "many",
        "more", "most", "much", "must", "need", "news", "only", "other", "over",
        "said", "same", "some", "such", "than", "that", "their", "them", "then",
        "there", "these", "they", "this", "those", "through", "under", "until",
        "very", "what", "when", "where", "which", "while", "will", "with", "would",
        "your", "yours", "amid", "gets", "new",
    }
)


class LinkError(Exception):
    """The index was malformed or the input was not usable."""


@dataclass
class LinkResult:
    """A body with internal links inserted, plus what was inserted."""

    article: str
    links: list[dict] = field(default_factory=list)

    def __iter__(self):
        return iter((self.article, self.links))


# --- terms that are never a link -----------------------------------------------


def _norm(term: str) -> str:
    return " ".join(str(term or "").lower().split())


def load_blocklist(path: str | Path | None = None) -> frozenset[str]:
    """The blocked link texts from ``data/link-blocklist.json``, lowercase."""
    data = json.loads(Path(path or BLOCKLIST_PATH).read_text(encoding="utf-8"))
    return frozenset(_norm(term) for term in data.get("terms") or [] if _norm(term))


BLOCKED = load_blocklist()


def blocked(term: str) -> bool:
    """Whether ``term`` may never be the text of an internal link."""
    key = _norm(term)
    return not key or key in BLOCKED or key.removeprefix("the ") in BLOCKED


# --- index -------------------------------------------------------------------


#: Month and weekday names are capitalized in a title but are never a topic to link on.
_CALENDAR = frozenset(
    {
        "january", "february", "march", "april", "june", "july", "august", "september",
        "october", "november", "december", "monday", "tuesday", "wednesday", "thursday",
        "friday", "saturday", "sunday",
    }
)


def _keywords(title: str) -> list[str]:
    """Proper nouns from a title: the words worth linking another article on.

    Titles are written in sentence case, so a capitalized word after the first is
    a proper noun ("Dogma", "Dungeon", "Switch") and a lowercase word is not.
    Everyday words in a headline ("adds", "price", "launches", "collaboration")
    used to be keywords too, which turned a word like "adds" in an unrelated
    article into a link. The first word is skipped because every title capitalizes
    it; names there are covered by the article's entities. Months, weekdays and
    numbers are never keywords.
    """
    seen: set[str] = set()
    out: list[str] = []
    for position, word in enumerate(_WORD_RE.findall(title or "")):
        key = word.lower()
        if position == 0 or not word[0].isupper():
            continue
        if len(key) < 4 or key in _STOPWORDS or key in _CALENDAR or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def build_index(articles: Iterable[dict], path: str | Path | None = None) -> dict:
    """Build (and optionally save) the entity/keyword index for ``articles``."""
    records: list[dict] = []
    by_entity: dict[str, list[str]] = {}
    by_keyword: dict[str, list[str]] = {}
    for article in articles:
        article_id = str(article.get("id") or "").strip()
        if not article_id:
            continue
        entities = [str(e).strip() for e in article.get("entities") or [] if str(e).strip()]
        keywords = _keywords(str(article.get("title") or ""))
        pub_date = article.get("pubDate") or article.get("pub_date")
        record = {
            "id": article_id,
            "title": str(article.get("title") or ""),
            "category": str(article.get("category") or ""),
            "pubDate": _iso(pub_date),
            "entities": entities,
            "keywords": keywords,
            "url": f"/news/{article_id}",
        }
        records.append(record)
        for entity in entities:
            by_entity.setdefault(entity.lower(), []).append(article_id)
        for keyword in keywords:
            by_keyword.setdefault(keyword, []).append(article_id)
    index = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "articles": records,
        "by_entity": by_entity,
        "by_keyword": by_keyword,
    }
    if path is not None:
        save_index(index, path)
    return index


def save_index(index: dict, path: str | Path | None = None) -> Path:
    path = Path(path) if path else DEFAULT_INDEX_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def load_index(path: str | Path | None = None) -> dict:
    path = Path(path) if path else DEFAULT_INDEX_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def _iso(value: Any) -> str:
    if isinstance(value, dt.datetime):
        return value.astimezone(dt.timezone.utc).isoformat()
    if isinstance(value, dt.date):
        return dt.datetime(value.year, value.month, value.day, tzinfo=dt.timezone.utc).isoformat()
    return str(value or "")


def _published(value: Any) -> dt.datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _eligible(record: dict, self_id: str, now: dt.datetime) -> bool:
    if record["id"] == self_id:
        return False
    published = _published(record.get("pubDate"))
    if published is None:
        return False
    return now - published >= MIN_AGE


# --- related -----------------------------------------------------------------


def select_related(
    index: dict,
    article_id: str,
    *,
    now: dt.datetime | None = None,
    limit: int = RELATED_LIMIT,
) -> list[dict]:
    """Return up to ``limit`` related articles, ranked by shared entity and category."""
    now = now or dt.datetime.now(dt.timezone.utc)
    records = {record["id"]: record for record in index.get("articles") or []}
    self_record = records.get(article_id)
    if self_record is None:
        raise LinkError(f"article {article_id!r} is not in the index")
    self_entities = {e.lower() for e in self_record.get("entities") or []}
    self_keywords = set(self_record.get("keywords") or [])
    scored: list[tuple[int, dt.datetime, dict]] = []
    for record in records.values():
        if not _eligible(record, article_id, now):
            continue
        shared_entities = len(self_entities & {e.lower() for e in record.get("entities") or []})
        shared_keywords = len(self_keywords & set(record.get("keywords") or []))
        same_category = 1 if record.get("category") and record.get("category") == self_record.get("category") else 0
        score = 2 * shared_entities + same_category + shared_keywords
        if score <= 0:
            continue
        published = _published(record.get("pubDate")) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)
        scored.append((score, published, record))
    scored.sort(key=lambda item: (-item[0], -item[1].timestamp()))
    return [
        {"id": record["id"], "title": record["title"], "category": record["category"], "url": record["url"]}
        for _score, _published_at, record in scored[:limit]
    ]


# --- inline links ------------------------------------------------------------


def split_front_matter(article: str) -> tuple[str, str]:
    match = _FRONT_MATTER_RE.match(article)
    return (match.group(1), match.group(2)) if match else ("", article)


def has_sources_section(article: str) -> bool:
    _front, body = split_front_matter(article)
    return any(_SOURCES_HEADING_RE.match(line) for line in body.splitlines())


def _link_spans(line: str) -> list[tuple[int, int]]:
    spans = [(m.start(), m.end()) for m in _LINK_SPAN_RE.finditer(line)]
    spans += [(m.start(), m.end()) for m in _URL_RE.finditer(line)]
    return spans


def _in_spans(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < span_end and end > span_start for span_start, span_end in spans)


def _about(entity: str, title: str) -> bool:
    """Whether an article's headline is about ``entity``: at least half its words are in the title.

    An article lists every platform and product it mentions as an entity ("PlayStation 5",
    "Xbox Series X"), but only the ones its headline names are what it is *about*. Linking the
    phrase "PlayStation 5" in any article to a story that merely lists it sent readers to
    unrelated pages.
    """
    wanted = [word.lower() for word in _WORD_RE.findall(entity or "")]
    present = {word.lower() for word in _WORD_RE.findall(title or "")}
    return bool(wanted) and 2 * sum(1 for word in wanted if word in present) >= len(wanted)


def _candidates(index: dict, self_id: str, now: dt.datetime) -> list[tuple[str, dict, bool]]:
    """``(term, record, is_keyword)`` for every linkable term, longest terms first.

    A term is linkable only when it is not blocked, is not a broad subject that
    ``HUB_MIN_ARTICLES`` or more articles list, and (for an entity) the target's
    headline is about it. A title keyword must also be a word of one of the
    target's own linkable entities ("Firefight" in "Halo ... adds Firefight"),
    never a stray headline word ("Edition", "Game").
    """
    records = {record["id"]: record for record in index.get("articles") or []}
    by_entity = index.get("by_entity") or {}

    def linkable_entity(term: str, record: dict) -> bool:
        return (
            not blocked(term)
            and len(set(by_entity.get(term) or [])) < HUB_MIN_ARTICLES
            and _about(term, record.get("title", ""))
        )

    pairs: list[tuple[str, dict, bool]] = []
    for term in sorted(by_entity, key=len, reverse=True):
        for article_id in by_entity[term]:
            record = records.get(article_id)
            if record and _eligible(record, self_id, now) and linkable_entity(term, record):
                pairs.append((term, record, False))
    for term in sorted(index.get("by_keyword") or {}, key=len, reverse=True):
        if blocked(term):
            continue
        for article_id in index["by_keyword"][term]:
            record = records.get(article_id)
            if not record or not _eligible(record, self_id, now):
                continue
            owners = [
                entity for entity in record.get("entities") or []
                if term in {word.lower() for word in _WORD_RE.findall(entity)}
                and linkable_entity(entity.lower(), record)
            ]
            if owners:
                pairs.append((term, record, True))
    return pairs


_INTERNAL_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\((/news/([^)\s#?]+)[^)]*)\)")


def bad_internal_link(label: str, target_title: str | None) -> str | None:
    """Why an internal link with text ``label`` to an article titled ``target_title`` is bad, or None.

    Shared rule with checks/check-articles.mjs: the text is never a blocked term,
    and at least half of its words appear in the target's headline (the link
    names what the target is about). An unknown target is left to the gates.
    """
    if blocked(label):
        return f'"{label}" is a blocked link text'
    if target_title is not None and not _about(label, target_title):
        return f'"{label}" is not what "{target_title}" is about'
    return None


def strip_bad_links(body: str, index: dict) -> tuple[str, list[dict]]:
    """Turn every bad internal link in ``body`` back into its plain text.

    The linker never creates one, but a draft may arrive with links of its own.
    """
    titles = {record["id"]: record.get("title", "") for record in index.get("articles") or []}
    removed: list[dict] = []

    def replace(match: re.Match) -> str:
        label, slug = match.group(1), match.group(3).strip("/")
        reason = bad_internal_link(label, titles.get(slug))
        if reason is None:
            return match.group(0)
        removed.append({"term": label, "url": match.group(2), "reason": reason})
        return label

    return _INTERNAL_LINK_RE.sub(replace, body), removed


#: A capitalized word or a number right after the match continues a longer name ("Xbox One", "Hitman 3").
_NAME_CONTINUES_RE = re.compile(r"^ (?:[A-Z]|\d)")
#: The capitalized word right before the match, and what precedes it.
_NAME_BEFORE_RE = re.compile(r"(.*?)([A-Z][\w'’-]*) $")
#: Text before a word that makes it the first word of its sentence (a line start, list marker or end punctuation).
_SENTENCE_START_RE = re.compile(r"(?:^|[.!?:;]|^\s*(?:[-*+]|\d+[.)]))[\s\"'“‘(]*$")


def _sentence_initial(line: str, start: int) -> bool:
    return bool(_SENTENCE_START_RE.search(line[:start]))


def _inside_longer_name(line: str, match: re.Match) -> bool:
    """Whether the match is only part of a longer proper name in the text.

    Linking "Xbox" in "Xbox One" wrote "[Xbox](...) One": the article no longer
    named its own entity "Xbox One" and the publish gate failed it. The term is
    part of a longer name when a capitalized word or number follows it, or when
    a capitalized word that does not start the sentence comes before it.
    """
    if _NAME_CONTINUES_RE.match(line[match.end():]):
        return True
    before = _NAME_BEFORE_RE.fullmatch(line[:match.start()])
    return bool(before) and not _sentence_initial(line, len(before.group(1)))


def _find(line: str, term: str, spans: list[tuple[int, int]], *, keyword: bool = False) -> re.Match | None:
    """The first linkable mention of ``term`` in ``line``.

    A title keyword is a proper noun ("Complete" in "Nioh 3 and Complete Edition
    ..."), so it only matches a word written with a capital that is not merely
    the start of a sentence; the verb "complete" is never linked.
    """
    pattern = re.compile(rf"(?<![\w-]){re.escape(term)}(?![\w-])", re.IGNORECASE)
    for match in pattern.finditer(line):
        if _in_spans(match.start(), match.end(), spans) or _inside_longer_name(line, match):
            continue
        if keyword and (not match.group(0)[0].isupper() or _sentence_initial(line, match.start())):
            continue
        return match
    return None


def add_links(
    article: str,
    index: dict,
    *,
    self_id: str,
    now: dt.datetime | None = None,
    max_links: int = MAX_LINKS,
) -> LinkResult:
    """Insert up to ``max_links`` inline internal links into the article body."""
    now = now or dt.datetime.now(dt.timezone.utc)
    front, body = split_front_matter(article)
    body, removed = strip_bad_links(body, index)
    for item in removed:
        logger.warning("removed a bad internal link: %s", item["reason"])
    candidates = _candidates(index, self_id, now)

    used_targets: set[str] = set()
    used_terms: set[str] = set()
    links: list[dict] = []

    lines = body.splitlines(keepends=True)
    in_fence = False
    in_sources = False
    for position, raw_line in enumerate(lines):
        if len(links) >= max_links:
            break
        stripped = raw_line.rstrip("\r\n")
        ending = raw_line[len(stripped):]
        if _FENCE_RE.match(stripped):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _SOURCES_HEADING_RE.match(stripped):
            in_sources = True
            continue
        if in_sources and _HEADING_RE.match(stripped):
            in_sources = False
        if in_sources or _HEADING_RE.match(stripped):
            continue

        line = stripped
        changed = True
        while changed and len(links) < max_links:
            changed = False
            spans = _link_spans(line)
            for term, record, is_keyword in candidates:
                if term in used_terms or record["id"] in used_targets:
                    continue
                match = _find(line, term, spans, keyword=is_keyword)
                if match is None:
                    continue
                label = match.group(0)
                line = f"{line[:match.start()]}[{label}]({record['url']}){line[match.end():]}"
                used_terms.add(term)
                used_targets.add(record["id"])
                links.append({"id": record["id"], "term": label, "url": record["url"], "line": position})
                changed = True
                break
        lines[position] = line + ending

    return LinkResult(article=front + "".join(lines), links=links)


__all__ = [
    "BLOCKLIST_PATH",
    "DEFAULT_INDEX_PATH",
    "HUB_MIN_ARTICLES",
    "MAX_LINKS",
    "RELATED_LIMIT",
    "LinkError",
    "LinkResult",
    "add_links",
    "bad_internal_link",
    "blocked",
    "build_index",
    "has_sources_section",
    "load_index",
    "save_index",
    "select_related",
    "split_front_matter",
    "strip_bad_links",
]
