"""SEO stage: draft search metadata for an article with the 'fast' role.

The "fast" model family drafts the wording (title, description, slug, category,
tags, canonical entities and cover-image alt text); **code owns the SEO**. Every
value is validated here and the model never writes HTML meta tags -- the site
layout and JSON-LD are generated in code (PLAN.md principle 2 and section 10).

Validation is code-only and independent of the model:

* Title and description lengths come from ``content_limits`` in config.yaml, the
  single source of truth shared with ``pipeline/gates.py`` and
  ``checks/check-articles.mjs``; ``slug`` <= 65 chars and a lowercase ASCII
  hyphenated token, ``category`` one of the site's categories.
* **No invented values.** The verifier's independent number/price/date/spec
  check (:func:`verify.extract_values`) is run over the title, description and
  alt text; a value that is not in the facts sheet -- or that the article body
  does not carry -- is a failure.
* **No unconfirmed claims.** A value the sheet marks as a rumor (``kind``
  ``"rumor"``) must not appear in the title or description.
* **No causal or contrast connectives.** A phrase that implies a cause, reason
  or contrast (``in contrast``, ``because``, ``driven by``, ``thanks to``,
  ``as a result``) is rejected in the title and description: code cannot prove
  the relationship from the facts, so the search snippet may not assert it.
* **No overlap rewritten as an origin.** A percentage paired with an origin
  phrase (``came from``, ``come from``) fails, because it turns the fact's
  stated overlap into an unsupported origin claim.

Formatting is fixed in code, not by the model. The slug is built here from the
final title (transliterated, hyphenated, cut to :data:`MAX_SLUG` at a word
boundary and de-duplicated) and tags and entities are normalized here before
validation. The model is asked again only for problems code cannot fix (title or
description length or content, or invented/unconfirmed values); if that second
answer also fails the story is dropped with :class:`SeoError`. Every field that
code rewrites is logged.

Entity names are canonicalized against ``data/entities.json`` (alias ``PS5`` ->
``PlayStation 5``) so the same product never appears under two names. A new
entity is added to that file only when the facts sheet supports it.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable, Iterable

import cluster
import verify
from gates import (
    outlets_named,
    _contains_run,
    _entity_tokens,
    entity_mention_failures,
    load_content_limits,
    load_content_rules,
    strip_protected_names,
    title_entity_coverage,
)
from json_schema import schema_errors
from providers import (
    PROJECT_ROOT,
    Generation,
    RunState,
    generate as default_generate,
)

DEFAULT_ENTITIES_PATH = PROJECT_ROOT / "data" / "entities.json"
DEFAULT_ARTICLES_DIR = PROJECT_ROOT / "src" / "content" / "articles"
DEFAULT_DRAFTS_DIR = PROJECT_ROOT / "drafts"

# Content length limits are the single source of truth in config.yaml under
# ``content_limits`` (also read by pipeline/gates.py and
# checks/check-articles.mjs). They are loaded here once for the module-level
# prompt, and re-read at call time so a config edit is picked up without a code
# change.
_DEFAULT_CONTENT_LIMITS = load_content_limits()
MAX_TITLE = _DEFAULT_CONTENT_LIMITS["max_title"]
MIN_DESC = _DEFAULT_CONTENT_LIMITS["min_description"]
MAX_DESC = _DEFAULT_CONTENT_LIMITS["max_description"]
#: A slug is the final title with spaces turned into hyphens, so a title within
#: the 65-character limit (``content_limits.max_title``) always fits whole. At 60
#: a 64-character title lost its last word ("...about-last-minute" became
#: "...about-last"), and a URL is permanent once the draft is merged.
MAX_SLUG = 65
MAX_ALT = 200
MIN_TAGS = 3
MAX_TAGS = 6
#: Longest tag that code will add itself when it has to fill a short tag list.
MAX_ADDED_TAG_CHARS = 40
#: Last resort for a story with too few entities to fill its tags: plain, always-true topic tags.
FALLBACK_TAGS = ("gaming-news", "video-games", "gaming")


def content_limits() -> dict:
    """Return the current content length limits from config.yaml."""
    return load_content_limits()

# Mirrors src/data/categories.ts (the source of truth re-exported by
# src/content.config.ts). test_seo.py asserts the two lists stay in sync.
ALLOWED_CATEGORIES = (
    "gaming-news",
    "pc",
    "playstation",
    "xbox",
    "nintendo",
    "hardware",
    "tech",
    "esports",
)

# Hype/filler the writer prompt bans; the same ban applies to search snippets.
BANNED_PHRASES = (
    "in today's fast-paced world",
    "game-changing",
    "revolutionary",
    "you won't believe",
    "shocking",
    "needless to say",
    "it's worth noting",
    "read on",
    "gamers everywhere",
)

# Filler and internal terms from the writer rules that must not appear in the
# search snippet (title and description). "facts sheet" appears here because it
# is a pipeline term, not reader language.
SNIPPET_BANNED_PHRASES = (
    "unlocks additional gear and opportunities",
    "mid-tier",
    "low confidence",
    "high confidence",
    "facts sheet",
    "no other details are confirmed",
)

# Connectives that link two facts as cause, reason or contrast. The writer may
# only use one when a numbered fact states that relationship, which a search
# snippet cannot prove, so the title and description must not use them at all.
CAUSAL_PHRASES = (
    "in contrast",
    "because",
    "driven by",
    "thanks to",
    "as a result",
    "rather than",
    "instead of",
)

# A percentage sorted with an origin phrase rewrites an overlap as "where it
# came from", which the writer rules forbid. A percentage in the same snippet as
# one of these phrases fails (PLAN.md principle 6 applied to search text).
OVERLAP_ORIGIN_PHRASES = (
    "came from",
    "come from",
)

# A percentage as it appears in reader text, used by the overlap-origin check.
_PERCENT_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?\s?%")

logger = logging.getLogger("gamersxpress.pipeline.seo")

SEO_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "slug": {"type": "string"},
        "category": {"type": "string"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "entities": {"type": "array", "items": {"type": "string"}},
        "imageAlt": {"type": "string"},
    },
    "required": ["title", "description", "slug", "category", "tags", "entities", "imageAlt"],
    "additionalProperties": False,
}

SYSTEM_INSTRUCTION = (
    "You write search metadata for one GamersXpress article. You receive the "
    "verified facts sheet and the article body. Reply with JSON only, no prose "
    "and no code fences, with exactly these fields: title, description, slug, "
    "category, tags, entities, imageAlt.\n"
    f"- title: at most {MAX_TITLE} characters, says what happened, no clickbait, "
    "no ALL CAPS, no exclamation marks, no trailing period.\n"
    f"- description: {MIN_DESC}-{MAX_DESC} characters, one or two plain sentences, one line.\n"
    f"- slug: lowercase ASCII words separated by hyphens, at most {MAX_SLUG} characters.\n"
    "- category: exactly one of the allowed categories listed below.\n"
    "- tags: 3 to 6 short lowercase tags from the facts sheet.\n"
    "- entities: organization, product or game names that appear in the facts sheet.\n"
    "- imageAlt: one honest sentence describing the cover image (its headline and category).\n"
    "Never invent a number, price, date, percentage, spec or version: use only "
    "values that appear in the facts sheet, and never state a rumor as fact. "
    "Every sentence must be supported by a claim in the facts sheet; omit "
    "anything unsupported rather than padding, and never write filler such as "
    "'unlocks additional gear and opportunities'. Never describe a cost as "
    "something players receive: a price is what players pay. Never invent "
    "labels such as 'mid-tier'. Never print confidence numbers or words like "
    "'low confidence'. Never use internal terms such as 'facts sheet' in the "
    "title or description; omit any detail that is not in the sheet. Name "
    "in-game currencies wherever an amount "
    "appears: '100,000 in-game DMZ Cash', never a bare dollar figure. "
    "Use only the calendar dates the facts sheet gives (for example "
    "'October 7'); never use relative-time words such as 'today', 'now', "
    "'currently', 'this week' or 'soon'. Never add the words 'full' or "
    "'complete' unless a fact states them. Include a sale, discount, trial "
    "or free weekend only when the facts sheet gives its date range or start "
    "date. Name the main game or product from the headline, every named "
    "character or product in the title, and the platforms in the entities "
    "field. "
    "State facts directly in the site's own voice and never name a news "
    "outlet or website in the title or description ('Eurogamer reports', "
    "'according to PC Gamer'): the sources are listed in the front matter. "
    "Keep an estimate's or rumor's hedge ('is estimated to', 'reportedly') in "
    "the same sentence, naming the firm that made an estimate. Never state an "
    "estimate or a rumor as fact. Never link facts with a causal or "
    "contrast connective ('in contrast', 'because', 'driven by', 'thanks to', "
    "'as a result', 'rather than', 'instead of') unless the facts sheet states "
    "that relationship, and never "
    "rewrite a percentage or overlap as an origin ('came from'). The "
    "slug is generated in code from the final title; do not copy a source "
    "headline."
)

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TAG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SeoError(Exception):
    """The model could not produce metadata that passed code validation."""


# --- entities ----------------------------------------------------------------


def load_entities(path: str | Path | None = None) -> list[dict]:
    """Return the canonical entity list, or an empty list when the file is absent."""
    path = Path(path) if path else DEFAULT_ENTITIES_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    entries = raw.get("entities", raw) if isinstance(raw, dict) else raw
    entities: list[dict] = []
    for entry in entries or []:
        if isinstance(entry, dict) and entry.get("canonical"):
            aliases = [str(a) for a in entry.get("aliases") or [] if str(a).strip()]
            entities.append({"canonical": str(entry["canonical"]), "aliases": aliases})
    return [entity for entity in entities if not cluster.is_descriptor_name(entity["canonical"])]


def save_entities(entities: list[dict], path: str | Path | None = None) -> Path:
    path = Path(path) if path else DEFAULT_ENTITIES_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"entities": [{"canonical": e["canonical"], "aliases": e.get("aliases", [])} for e in entities]}
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _entity_key(name: object) -> str:
    """Match key for an entity name: accent-folded and lowercased.

    Folding (:func:`cluster.strip_diacritics`) means "Marvel Tōkon: Fighting
    Souls" and "Marvel Tokon Fighting Souls" are the same entity, so a name with
    diacritics is never dropped as unknown.
    """
    return cluster.strip_diacritics(name).lower()


def _support_key(text: object) -> str:
    """Like :func:`_entity_key` but blind to possessives and punctuation, to look a name up in the facts text.

    "Marvel's Wolverine" and "Marvel Wolverine" are one name (Marvel's Wolverine, 2026-12-04: the facts said
    "Marvel's Wolverine", the gate wanted "Marvel Wolverine" and SEO dropped it as unsupported).
    """
    folded = re.sub(r"['\u2019]s\b", "", _entity_key(text))
    return " " + re.sub(r"[^a-z0-9]+", " ", folded).strip() + " "


def _alias_index(entities: Iterable[dict]) -> dict[str, str]:
    index: dict[str, str] = {}
    for entity in entities:
        canonical = entity["canonical"]
        index[_entity_key(canonical)] = canonical
        for alias in entity.get("aliases", []):
            index[_entity_key(alias)] = canonical
    return index


def canonicalize_entities(
    names: Iterable[str],
    facts: dict,
    entities: list[dict],
) -> tuple[list[str], list[dict]]:
    """Map model entity names to canonical names.

    Known names and aliases are canonicalized. An unknown name is kept only when
    the facts sheet supports it; the new entity is returned separately so the
    caller can persist it only after the whole result validates.
    """
    index = _alias_index(entities)
    facts_text = _support_key(_facts_text(facts))
    out: list[str] = []
    new_entities: list[dict] = []
    known = {entity["canonical"] for entity in entities}
    for raw in names:
        name = str(raw).strip()
        if not name:
            continue
        key = _entity_key(name)
        canonical = index.get(key)
        if canonical is None and cluster.is_descriptor_name(name):
            logger.info("dropping entity %r: a description, not a name", name)
            continue
        if canonical is None:
            if _support_key(name) not in facts_text:
                logger.info("dropping entity %r: not supported by the facts sheet", name)
                continue
            canonical = name
            if canonical not in known:
                new_entities.append({"canonical": canonical, "aliases": []})
                known.add(canonical)
        if canonical not in out:
            out.append(canonical)
    return out, new_entities


def canonicalize_text(text: str, entities: list[dict]) -> str:
    """Rewrite aliases in ``text`` to their canonical entity names.

    One pass over every entity's names, longest first, so a name that already
    contains an alias ("Nintendo Switch 2" holds the alias "Switch 2") is never
    rewritten a second time. When two entities share a name, the first wins.
    """
    mapping: dict[str, str] = {}
    for entity in entities:
        canonical = entity["canonical"]
        for candidate in {canonical, *entity.get("aliases", [])}:
            # A one-word name such as "Light" or "Desert" is also an ordinary word: never re-case it.
            if candidate and not (candidate.lower() == canonical.lower() and re.fullmatch(r"[A-Z][a-z]+", canonical)):
                mapping.setdefault(candidate.lower(), canonical)
    if not mapping:
        return text
    names = sorted((re.escape(name) for name in mapping), key=len, reverse=True)
    pattern = re.compile(rf"(?<![\w-])(?:{'|'.join(names)})(?![\w-])", re.IGNORECASE)
    return pattern.sub(lambda m: mapping.get(m.group(0).lower(), m.group(0)), text)


def _known_name_inside(phrase: str, facts: dict, entities: list[dict]) -> str:
    """``phrase``, or the longest known entity name inside it when the phrase itself would be dropped.

    A title phrase like "December PlayStation Plus" is demanded because it holds
    the known name "PlayStation Plus", but :func:`canonicalize_entities` drops the
    phrase itself (no entity and no claim spells it). The known name covers the
    phrase for the gate, so it is added instead and the draft can pass.
    """
    key = _entity_key(phrase)
    if key in _alias_index(entities) or _support_key(phrase) in _support_key(_facts_text(facts)):
        return phrase
    phrase_tokens = _entity_tokens(phrase)
    best: tuple[int, str] | None = None
    for entity in entities:
        for name in (entity["canonical"], *entity.get("aliases", [])):
            tokens = _entity_tokens(str(name or ""))
            if tokens and _contains_run(phrase_tokens, tokens) and (best is None or len(tokens) > best[0]):
                best = (len(tokens), entity["canonical"])
    return best[1] if best else phrase


def add_required_entities(
    names: list[str],
    *,
    title: str,
    article: Any,
    facts: dict,
    entities: list[dict],
) -> tuple[list[str], list[dict]]:
    """Add the entities the draft gates demand when the model left them out.

    The gates require the headline's main game or product and the facts sheet's
    top canonical entity among the front-matter entities. Both are known in
    code, so a model that forgets one never costs the draft a gate failure. The
    top entity is only added when the title or body names it. Returns the final
    canonical names and the new entities to persist.
    """
    required = [
        _known_name_inside(phrase, facts, entities)
        for phrase in title_entity_coverage(title, names, facts)
    ]
    canonical = ((facts or {}).get("coherence") or {}).get("canonical_entities") or []
    top = str(canonical[0]).strip() if canonical else ""
    if top and not entity_mention_failures(title, [top], article if isinstance(article, str) else str(article)):
        required.append(top)
    if not required:
        return names, []
    merged, new_entities = canonicalize_entities([*names, *required], facts, entities)
    return merged, new_entities


def drop_unmentioned_entities(names: list[str], *, title: str, article: Any) -> list[str]:
    """Keep only the entities the title or body actually names.

    A name the model adds from its own knowledge ("Valve" for a Steam story,
    "Activision" for a Call of Duty comparison) is a known entity, so
    ``canonicalize_entities`` keeps it without looking at the article. The
    publish gate then fails the draft ("entity not mentioned in the body or
    title"), so code drops such a name here instead: the gate's own mention
    check decides, so the two always agree.
    """
    text = article if isinstance(article, str) else str(article)
    return [name for name in names if not entity_mention_failures(title, [name], text)]


# --- slugs -------------------------------------------------------------------


def slugify(text: str) -> str:
    ascii_text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()


def existing_slugs(articles_dir: str | Path | None = None, drafts_dir: str | Path | None = None) -> set[str]:
    """Slugs already used by published articles and drafts (missing dirs are empty)."""
    slugs: set[str] = set()
    for directory in (articles_dir or DEFAULT_ARTICLES_DIR, drafts_dir or DEFAULT_DRAFTS_DIR):
        path = Path(directory)
        if not path.is_dir():
            continue
        for item in path.glob("*.md"):
            slugs.add(item.stem.lower())
    return slugs


def truncate_slug(slug: str, limit: int = MAX_SLUG) -> str:
    """Cut ``slug`` to at most ``limit`` characters at a word boundary.

    A single word longer than ``limit`` cannot be cut at a hyphen, so it is cut
    hard. The result is always a valid lowercase hyphenated slug (or empty).
    """
    slug = slug.strip("-")
    if len(slug) <= limit:
        return slug
    cut = slug[:limit]
    if "-" in cut:
        cut = cut.rsplit("-", 1)[0]
    return cut.strip("-")


def unique_slug(base: str, existing: set[str]) -> str:
    """Return a slug that is not already in ``existing`` and is <= :data:`MAX_SLUG`.

    The slug is built from ``base`` (the final title): ASCII, lowercase and
    hyphen-separated, then cut at a word boundary so a long title never exceeds
    the length limit. A collision gets a ``-2``, ``-3`` ... suffix.
    """
    slug = truncate_slug(slugify(base)) or "article"
    if slug not in existing:
        return slug
    counter = 2
    while True:
        suffix = f"-{counter}"
        stem = truncate_slug(slug, MAX_SLUG - len(suffix)) or "article"
        candidate = f"{stem}{suffix}"
        if candidate not in existing:
            return candidate
        counter += 1


def normalize_tags(tags: Any, *, limit: int = MAX_TAGS) -> list[str]:
    """Normalize tags to the lowercase hyphenated tag format.

    The model often returns human labels such as ``"game pass"``. Code trims,
    lowercases, hyphenates, drops empties, dedupes and caps the count so a
    formatting slip never costs a model retry.
    """
    if isinstance(tags, str):
        raw: Iterable[Any] = [tags]
    elif isinstance(tags, (list, tuple)):
        raw = tags
    else:
        return []
    out: list[str] = []
    for item in raw:
        tag = slugify(item)
        if not tag or tag in out:
            continue
        out.append(tag)
    if limit and len(out) > limit:
        out = out[:limit]
    return out


def complete_tags(
    tags: Any,
    *,
    entities: Iterable[Any] = (),
    category: Any = None,
    minimum: int = MIN_TAGS,
    limit: int = MAX_TAGS,
) -> list[str]:
    """Fill a short tag list up to ``minimum`` without asking the model again.

    The model sometimes returns two tags, or three that collapse into two once they are normalized.
    That used to cost a retry and, on a second miss, the whole story. The missing tags are taken, in
    order, from the story's canonical entities (names the article itself uses), then its category,
    then :data:`FALLBACK_TAGS`. A tag code adds must be a valid slug of at most
    :data:`MAX_ADDED_TAG_CHARS` characters and new to the list. A list that is already long enough
    is only normalized and capped, never added to.
    """
    out = normalize_tags(tags, limit=limit)
    candidates = [slugify(entity) for entity in entities if isinstance(entity, str)]
    if category in ALLOWED_CATEGORIES:
        candidates.append(category)
    candidates.extend(FALLBACK_TAGS)
    for tag in candidates:
        if len(out) >= minimum:
            break
        if tag and tag not in out and len(tag) <= MAX_ADDED_TAG_CHARS and _TAG_RE.fullmatch(tag):
            out.append(tag)
    return out[:limit]


# --- prompt ------------------------------------------------------------------


def _load_facts(facts: Any) -> dict:
    if isinstance(facts, dict):
        return facts
    if isinstance(facts, (str, Path)):
        path = Path(facts)
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
        if isinstance(facts, str):
            return json.loads(facts)
    raise TypeError("facts must be a dict, a JSON string or a path to a facts sheet")


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


def _front_matter_body(article: Any) -> str:
    match = re.match(r"^---\r?\n.*?\r?\n---\r?\n?(.*)$", _as_text(article), re.DOTALL)
    return match.group(1) if match else _as_text(article)


def _facts_text(facts: dict) -> str:
    parts: list[str] = []
    for claim in facts.get("claims") or []:
        parts.append(str(claim.get("claim", "")))
        parts.append(str(claim.get("value", "")))
    return "\n".join(parts)


def build_prompt(
    article: Any,
    facts: Any,
    *,
    entities: list[dict] | None = None,
    errors: list[str] | None = None,
) -> str:
    sheet = facts if isinstance(facts, str) else json.dumps(facts, indent=2, ensure_ascii=False)
    known = ", ".join(entity["canonical"] for entity in (entities or []))
    parts = [
        SYSTEM_INSTRUCTION,
        "",
        "Allowed categories: " + ", ".join(ALLOWED_CATEGORIES) + ".",
        "Known entities (prefer these exact names): " + (known or "(none)"),
        "",
        "Article body:",
        _front_matter_body(article),
        "",
        "Facts sheet:",
        sheet,
        "",
    ]
    if errors:
        parts.append("Your previous answer was invalid for these reasons:")
        parts.extend(f"- {error}" for error in errors)
        parts.append("Fix every problem and reply with valid JSON only.")
        parts.append("")
    parts.append("JSON:")
    return "\n".join(parts)


# --- validation --------------------------------------------------------------


def _coerce(raw: Any) -> Any:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        match = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
        if match:
            text = match.group(1).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if start != -1 and end > start:
                try:
                    return json.loads(text[start : end + 1])
                except json.JSONDecodeError:
                    return None
        return None
    return None


def _mask_entities(text: str, entities: list[dict]) -> str:
    """Remove entity names so digits inside product names (PS5, RTX 5090) are not read as facts."""
    for entity in entities:
        for candidate in {entity["canonical"], *entity.get("aliases", [])}:
            if candidate:
                text = re.sub(re.escape(candidate), " ", text, flags=re.IGNORECASE)
    return text


#: Subtitle breaks: a title cut at one of these keeps its main part, which is a whole title on its own.
_TITLE_SUBTITLES = (": ", " - ", " \u2014 ", " \u2013 ", " | ")
#: The shortest main part a title may keep when a subtitle is dropped.
MIN_TITLE_KEEP = 20
#: A trailing clause that only adds context: the title before it is still true and complete without it.
_TITLE_TAIL_RE = re.compile(r" (?:with|including|alongside|featuring|following|amid) ", re.IGNORECASE)


def fit_title(title: object, limit: int) -> str:
    """Shorten an over-long title in code: drop the subtitle, or a trailing "with ..." clause, when the main part is
    still a title. Anything else is returned over-long for the model to rewrite, because cutting words off the end
    changes the news: "okay to throw away PlayStation 5 boxes" once lost its "boxes" (2026-12-28)."""
    text = " ".join(str(title or "").split())
    if len(text) <= limit:
        return text
    for separator in _TITLE_SUBTITLES:
        head = text.split(separator, 1)[0].rstrip(" ,:;-\u2013\u2014|")
        if MIN_TITLE_KEEP <= len(head) <= limit:
            return head
    for match in reversed(list(_TITLE_TAIL_RE.finditer(text))):
        head = text[: match.start()].rstrip(" ,:;-\u2013\u2014|")
        if MIN_TITLE_KEEP <= len(head) <= limit and not _QUALIFIER_RE.search(text[match.start():]):
            return head
    return text


def _writer_title(article: Any) -> str:
    """The title in the draft's own front matter, or an empty string."""
    match = re.match(r"^---\r?\n(.*?)\r?\n---", _as_text(article), re.DOTALL)
    line = re.search(r"^title:[ \t]*(.+?)[ \t]*\r?$", match.group(1), re.MULTILINE) if match else None
    return line.group(1).strip("\"'") if line else ""


#: Wording that says the same in fewer characters. Used only on a description that is over its limit.
_SAFE_SHORTENINGS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"\bin order to\b", re.IGNORECASE), "to"),
    (re.compile(r"\ba total of\s+", re.IGNORECASE), ""),
    (re.compile(r"\bapproximately\b", re.IGNORECASE), "about"),
    (re.compile(r"\bas well as\b", re.IGNORECASE), "and"),
    (re.compile(r"\bthe fact that\b", re.IGNORECASE), "that"),
    (re.compile(r"\ba number of\b", re.IGNORECASE), "several"),
    (re.compile(r"\bnumerous\b", re.IGNORECASE), "many"),
    # filler that carries no fact (never a time word such as "now" or "recently", which the checks forbid anyway)
    (re.compile(r"\b(?:also|really|very|quite|simply|actually)\s+", re.IGNORECASE), ""),
)
#: Words that may carry a qualifier or a denial. Text containing one is never cut off a description: dropping
#: "but only after launch" or "not confirmed" would change what the description says.
_QUALIFIER_RE = re.compile(
    r"\b(?:but|however|although|though|unless|except|despite|only|yet|whereas|if|until|pending|subject|"
    r"not|no|never|without|rather|instead|unconfirmed|rumou?red?|reportedly|allegedly|expected|may|might|could)\b|n't",
    re.IGNORECASE,
)
#: A trailing clause may be dropped only if it starts with one of these: they add context to a finished main clause,
#: so what is left is still a complete statement.
_TAIL_STARTERS = (
    "with", "including", "and", "as", "after", "before", "following", "alongside", "featuring", "adding",
    "bringing", "marking", "plus", "ahead of", "ending", "giving", "making",
)


def _one_line(text: object) -> str:
    return " ".join(str(text or "").split())


def _tidy_spaces(text: str) -> str:
    return re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s{2,}", " ", text)).strip()


def fit_description(description: object, *, min_length: int, max_length: int) -> str:
    """Bring an over-long description inside its limit in code, or return it unchanged (on one line).

    Only a repair that fully fits is used. In order: wording that says the same in fewer characters; whole trailing
    sentences; a trailing clause that starts with a connecting word such as "with" or "including". Nothing that
    contains a qualifier or a denial is ever dropped, and a clause is never cut off the main sentence, so the
    description never says more, or something different. A description that is short enough, or that cannot be fixed
    this safely, goes on to the model's retry exactly as before.
    """
    original = _one_line(description)
    if len(original) <= max_length or len(original) < min_length:
        return original
    text = original
    for pattern, replacement in _SAFE_SHORTENINGS:
        text = _tidy_spaces(pattern.sub(replacement, text))
        if min_length <= len(text) <= max_length:
            return text
    sentences = re.split(r"(?<=[.!?])\s+", text)
    while len(sentences) > 1 and len(" ".join(sentences)) > max_length:
        if _QUALIFIER_RE.search(sentences[-1]) or len(" ".join(sentences[:-1])) < min_length:
            break
        sentences.pop()
    text = " ".join(sentences)
    if min_length <= len(text) <= max_length:
        return text
    while len(text) > max_length:
        cut = text.rfind(", ")
        if cut < min_length:
            break
        tail = text[cut + 2:]
        starter = tail.lower()
        if not any(starter == word or starter.startswith(word + " ") for word in _TAIL_STARTERS) or _QUALIFIER_RE.search(tail):
            break
        text = text[:cut].rstrip(" ,;:") + "."
    return text if min_length <= len(text) <= max_length else original


_DANGLING_WORDS_RE = re.compile(r"\s+(?:on|in|by|from|until|for|at|of|the|a|an|this|next)$", re.IGNORECASE)


def _without_value(text: str, raw: str) -> str:
    cut = re.sub(re.escape(raw), " ", text, count=1, flags=re.IGNORECASE)
    cut = " ".join(cut.split()).strip(" ,:;-\u2013\u2014|")
    while _DANGLING_WORDS_RE.search(cut):
        cut = _DANGLING_WORDS_RE.sub("", cut)
    return cut


def repair_title(title: object, *, article: Any, facts: dict, entities: list[dict], config: dict) -> str:
    """The title, repaired in code before validation so a fixable slip costs no model retry.

    A date the title gives that the article body or the facts sheet does not state is removed (the sheet's
    value stays the authority). Dates are the only values removed: a model number such as the "2" in a title
    may be part of the product name, so it is left for the model to fix. Then the title is fitted to its limit.
    """
    if not isinstance(title, str) or not title.strip():
        return title if isinstance(title, str) else ""
    limit = content_limits()["max_title"]
    text = " ".join(title.split())
    body_tokens = {value["token"] for value in _values_in(_front_matter_body(article), config, entities)}
    facts_tokens = {value["token"] for value in _values_in(_facts_text(facts), config, entities)}
    for value in _values_in(text, config, entities):
        if not value["token"].startswith("D:"):
            continue
        if value["token"] not in body_tokens or value["token"] not in facts_tokens:
            cut = _without_value(text, value["raw"])
            if cut:
                text = cut
    return fit_title(text, limit)


def _values_in(text: str, config: dict, entities: list[dict]) -> list[dict]:
    return verify.extract_values(_mask_entities(text, entities), config)


_DOLLAR_RE = re.compile(r"(?<![\w])(?:US\$|USD|\$)\s?\d", re.IGNORECASE)
_IN_GAME_VALUE_RE = re.compile(
    r"\b([A-Z][A-Za-z0-9 ]*?(?:Cash|Credits|Coins|Points|Gold|Tokens|Bucks))\b"
)


def _in_game_currency_names(facts: dict) -> list[str]:
    """Currency names tied to in-game amounts in the sheet's claim values.

    A claim value that mentions in-game currency (for example "100,000 in-game
    DMZ Cash") names a currency that any matching dollar figure in the snippet
    must carry (rule: name in-game currencies everywhere).
    """
    names: set[str] = set()
    for claim in facts.get("claims") or []:
        value = str(claim.get("value", "") or "")
        if "in-game" not in value.lower():
            continue
        for match in _IN_GAME_VALUE_RE.finditer(value):
            names.add(re.sub(r"\s+", " ", match.group(1)).strip())
    return sorted(name for name in names if name)


def validate(
    data: dict,
    *,
    article: Any,
    facts: dict,
    entities: list[dict],
    config: dict | None = None,
    limits: dict | None = None,
) -> list[str]:
    """Return every code-validation error for ``data`` (empty list means valid)."""
    config = config if config is not None else verify.load_verify_config()
    limits = limits if limits is not None else content_limits()
    max_title = limits["max_title"]
    min_desc = limits["min_description"]
    max_desc = limits["max_description"]
    errors: list[str] = []

    title = data.get("title", "")
    description = data.get("description", "")
    slug = data.get("slug", "")
    category = data.get("category", "")
    tags = data.get("tags", [])
    alt = data.get("imageAlt", "")

    for label, text in (("title", title), ("description", description)):
        named = outlets_named(text, facts) if isinstance(text, str) else []
        if named:
            errors.append(
                f"{label} names a source outlet ({', '.join(map(repr, named))}); state the "
                "fact directly, sources are listed in the front matter"
            )

    if not isinstance(title, str) or not title.strip():
        errors.append("title is empty")
    else:
        if len(title) > max_title:
            errors.append(f"title is {len(title)} characters (max {max_title})")
        if title.rstrip().endswith("."):
            errors.append("title must not end with a period")
        if "!" in title:
            errors.append("title must not contain an exclamation mark")
        if any(ch.isalpha() for ch in title) and title == title.upper():
            errors.append("title must not be ALL CAPS")

    snippet = f"{title}\n{description}".lower()
    for phrase in BANNED_PHRASES + SNIPPET_BANNED_PHRASES:
        if phrase in snippet:
            errors.append(f"title or description contains banned phrase: {phrase!r}")

    # Causal and contrast connectives are banned from the snippet: code cannot
    # prove the relationship from the facts, so the search text must not assert
    # it (writer rule: no causal or contrast connectives).
    for phrase in CAUSAL_PHRASES:
        if phrase in snippet:
            errors.append(f"title or description uses a causal or contrast phrase: {phrase!r}")

    # A percentage paired with an origin phrase rewrites a stated overlap as
    # "where it came from" (writer rule: never turn an overlap into an origin).
    if _PERCENT_RE.search(f"{title}\n{description}"):
        for phrase in OVERLAP_ORIGIN_PHRASES:
            if phrase in snippet:
                errors.append(
                    f"title or description turns a percentage into an origin phrase: {phrase!r}"
                )

    # Relative-time wording makes the snippet go stale (writer rule: calendar
    # dates only). The writer replaces "today"/"now" with the sheet's date.
    rules = load_content_rules()
    relative_snippet = strip_protected_names(f"{title}\n{description}").lower()
    for phrase in rules["relative_time_phrases"]:
        phrase = str(phrase).strip().lower()
        if phrase and re.search(rf"(?<![\w-]){re.escape(phrase)}(?![\w-])", relative_snippet):
            errors.append(f"title or description uses relative-time wording: {phrase!r}")

    # "full" and "complete" are hype unless a fact states them.
    facts_lower = _facts_text(facts).lower()
    for word in rules["completeness_words"]:
        word = str(word).strip().lower()
        if not word:
            continue
        if re.search(rf"\b{re.escape(word)}\b", snippet) and not re.search(
            rf"\b{re.escape(word)}\b", facts_lower
        ):
            errors.append(f"title or description adds the word {word!r} that no fact states")

    if not isinstance(description, str):
        errors.append("description is not a string")
    else:
        if len(description) < min_desc or len(description) > max_desc:
            errors.append(f"description is {len(description)} characters (need {min_desc}-{max_desc})")
        if "\n" in description:
            errors.append("description must be a single line")

    if not isinstance(slug, str) or not SLUG_RE.fullmatch(slug or ""):
        errors.append(f"slug must be lowercase ASCII words separated by hyphens: {slug!r}")
    elif len(slug) > MAX_SLUG:
        errors.append(f"slug is {len(slug)} characters (max {MAX_SLUG})")

    if category not in ALLOWED_CATEGORIES:
        errors.append(f"category must be one of {', '.join(ALLOWED_CATEGORIES)}: {category!r}")

    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        errors.append("tags must be a list of strings")
    elif not MIN_TAGS <= len(tags) <= MAX_TAGS:
        errors.append(f"tags must have {MIN_TAGS} to {MAX_TAGS} entries, got {len(tags)}")
    else:
        for tag in tags:
            if not _TAG_RE.fullmatch(tag):
                errors.append(f"tag must be a lowercase hyphenated slug: {tag!r}")

    if not isinstance(alt, str) or not alt.strip():
        errors.append("imageAlt is empty")
    else:
        if len(alt) > MAX_ALT:
            errors.append(f"imageAlt is {len(alt)} characters (max {MAX_ALT})")
        if "\n" in alt:
            errors.append("imageAlt must be a single line")

    # No invented values: run the verifier's independent number check on the
    # generated text, against both the facts sheet and the article body.
    body = _front_matter_body(article)
    facts_tokens = {value["token"] for value in _values_in(_facts_text(facts), config, entities)}
    body_tokens = {value["token"] for value in _values_in(body, config, entities)}
    for field in ("title", "description", "imageAlt"):
        for value in _values_in(data.get(field, "") or "", config, entities):
            if value["token"] not in facts_tokens:
                errors.append(f"{field} contains a value not in the facts sheet: {value['raw']!r}")
            if value["token"] not in body_tokens:
                errors.append(f"{field} mentions {value['raw']!r} but the article body does not")

    # No unconfirmed claims: a rumor's value must not appear in the snippet.
    title_desc = f"{title}\n{description}".lower()
    for claim in facts.get("claims") or []:
        value = str(claim.get("value", "")).strip()
        if claim.get("kind") == "rumor" and len(value) >= 3 and value.lower() in title_desc:
            errors.append(f"title or description states a rumor as fact: {value!r}")

    # In-game currency amounts must name the currency: a bare dollar figure in
    # the snippet that the sheet ties to an in-game currency fails.
    currency_names = _in_game_currency_names(facts)
    for field in ("title", "description"):
        text = str(data.get(field) or "")
        if not _DOLLAR_RE.search(text):
            continue
        for name in currency_names:
            if name.lower() not in text.lower():
                errors.append(
                    f"{field} uses a dollar amount for the in-game currency {name!r} without naming it"
                )

    return errors


# --- stage -------------------------------------------------------------------


def generate_seo(
    article: Any,
    facts: Any,
    *,
    run_state: RunState | None = None,
    generate: Callable[..., Generation] = default_generate,
    prompt: str | None = None,
    entities_path: str | Path | None = None,
    articles_dir: str | Path | None = None,
    drafts_dir: str | Path | None = None,
    config: dict | None = None,
    **kwargs: Any,
) -> dict:
    """Draft and validate SEO metadata, retrying the model once on failure.

    Returns a dict with ``title``, ``description``, ``slug``, ``category``,
    ``tags``, ``entities`` (canonical) and ``imageAlt``, plus a ``generator``
    block recording the provider/model/family that served the call. Raises
    :class:`SeoError` when both attempts fail validation.
    """
    sheet = _load_facts(facts)
    entities = load_entities(entities_path)
    existing = existing_slugs(articles_dir, drafts_dir)
    config = config if config is not None else verify.load_verify_config()

    errors: list[str] = []
    for attempt in range(2):
        if attempt == 0 and prompt is not None:
            current_prompt = prompt
        else:
            current_prompt = build_prompt(article, sheet, entities=entities, errors=errors or None)
        generation = generate(
            "fast", current_prompt, json_schema=SEO_SCHEMA, run_state=run_state, **kwargs
        )
        data = _coerce(generation.value)
        if not isinstance(data, dict):
            errors = ["model output is not a JSON object"]
            continue
        schema_errs = schema_errors(data, SEO_SCHEMA)
        if schema_errs:
            errors = list(schema_errs)
            continue

        data = dict(data)
        for field in ("title", "description", "imageAlt"):
            if isinstance(data.get(field), str):
                normalized = canonicalize_text(data[field], entities)
                # "PS5" -> "PlayStation 5" must not push a title that fits over its limit.
                if field == "title" and len(normalized) > content_limits()["max_title"] >= len(data[field]):
                    normalized = data[field]
                if normalized != data[field]:
                    logger.info("seo normalized %s entity names: %r -> %r", field, data[field], normalized)
                data[field] = normalized

        # Repair the title in code (too long, or a date the body does not state) before the slug and validation.
        repaired = repair_title(data.get("title"), article=article, facts=sheet, entities=entities, config=config)
        if repaired != data.get("title"):
            logger.info("seo repaired title: %r -> %r", data.get("title"), repaired)
            data["title"] = repaired
        # Still too long on the last try: the draft's own title, which the fact checker has already read.
        max_title = content_limits()["max_title"]
        own_title = _writer_title(article)
        if attempt == 1 and len(str(data.get("title") or "")) > max_title and 0 < len(own_title) <= max_title:
            logger.info("seo title still too long: %r -> the draft's own %r", data.get("title"), own_title)
            data["title"] = own_title

        # Repair the description's length in code too (a model that is told "162, max 160" often answers 162 again).
        limits = content_limits()
        fitted = fit_description(data.get("description"), min_length=limits["min_description"], max_length=limits["max_description"])
        if fitted != data.get("description") and isinstance(data.get("description"), str):
            logger.info("seo repaired description: %r -> %r", data.get("description"), fitted)
            data["description"] = fitted

        # Build the slug in code from the final title, cut to length and made
        # unique here so a long title or a collision never costs a model retry.
        # The model's slug and any source headline are never used.
        raw_slug = data.get("slug")
        data["slug"] = unique_slug(str(data.get("title") or ""), existing)
        if data["slug"] != raw_slug:
            logger.info("seo built slug in code from title: %r -> %r", raw_slug, data["slug"])

        # Normalize tags and entities in code before validating; only problems
        # code cannot fix (title/description wording, invented values) retry.
        raw_tags = data.get("tags")
        data["tags"] = normalize_tags(raw_tags)
        if data["tags"] != raw_tags:
            logger.info("seo normalized tags: %r -> %r", raw_tags, data["tags"])

        raw_entities = data.get("entities", [])
        data["entities"], new_entities = canonicalize_entities(raw_entities, sheet, entities)
        with_required, required_new = add_required_entities(
            data["entities"], title=str(data.get("title") or ""), article=article,
            facts=sheet, entities=entities,
        )
        if with_required != data["entities"]:
            logger.info("seo added required entities: %r -> %r", data["entities"], with_required)
            data["entities"], new_entities = with_required, required_new
        mentioned = drop_unmentioned_entities(
            data["entities"], title=str(data.get("title") or ""), article=_front_matter_body(article),
        )
        if mentioned != data["entities"]:
            logger.info(
                "seo dropped entities the article never names: %r",
                [name for name in data["entities"] if name not in mentioned],
            )
            data["entities"] = mentioned
            new_entities = [entity for entity in new_entities if entity["canonical"] in mentioned]
        if data["entities"] != raw_entities:
            logger.info("seo normalized entities: %r -> %r", raw_entities, data["entities"])

        # Too few tags is never worth a retry or a lost story: fill them from the story's own entities.
        completed = complete_tags(data["tags"], entities=data["entities"], category=data.get("category"))
        if completed != data["tags"]:
            logger.info("seo completed tags: %r -> %r", data["tags"], completed)
            data["tags"] = completed

        errors = validate(data, article=article, facts=sheet, entities=entities, config=config)
        if errors:
            logger.warning("seo attempt %d invalid: %s", attempt + 1, "; ".join(errors))
            continue

        if new_entities:
            save_entities(entities + new_entities, entities_path)
            logger.info("seo added %d new entity/entities", len(new_entities))
        logger.info("seo complete: slug=%s category=%s", data["slug"], data["category"])
        return {
            **data,
            "generator": {
                "provider": generation.provider,
                "model": generation.model,
                "family": generation.family,
            },
        }

    detail = "; ".join(errors) if errors else "unknown validation error"
    raise SeoError(f"SEO metadata failed validation after two attempts: {detail}")


__all__ = [
    "ALLOWED_CATEGORIES",
    "BANNED_PHRASES",
    "CAUSAL_PHRASES",
    "MAX_ALT",
    "MAX_DESC",
    "MAX_SLUG",
    "MAX_TAGS",
    "MAX_TITLE",
    "MIN_DESC",
    "MIN_TAGS",
    "OVERLAP_ORIGIN_PHRASES",
    "SEO_SCHEMA",
    "SNIPPET_BANNED_PHRASES",
    "SeoError",
    "build_prompt",
    "canonicalize_entities",
    "drop_unmentioned_entities",
    "canonicalize_text",
    "content_limits",
    "existing_slugs",
    "generate_seo",
    "load_entities",
    "complete_tags",
    "normalize_tags",
    "save_entities",
    "slugify",
    "truncate_slug",
    "unique_slug",
    "validate",
]
