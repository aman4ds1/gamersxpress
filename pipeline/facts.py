"""Facts stage: extract claims from gathered source text with the 'fast' role.

Input is the output of the gather stage (``data/gathered/<id>.json``). The
"fast" model family extracts JSON claims from the source texts: claim, value,
source_url, confidence (0..1), origin (who produced the claim, or "unstated"),
and kind (confirmed / reported / estimate / rumor / opinion).

Extraction runs **once per source**, one model call per source, so a long
article cannot crowd out the story's other sources. Each call sees only its own
source and extracts every distinct fact about the story's subject (features,
modes, dates, prices, platforms, named quotes) plus the headline's central
claim, up to a per-source maximum (``facts.max_claims_per_source`` in
config.yaml, default :data:`MAX_CLAIMS_PER_SOURCE`). Claims from all sources
are merged into one sheet afterwards.

The extracted JSON is validated against :data:`CLAIM_SCHEMA` in code; anything
that does not match raises :class:`FactsError` and the story is dropped. Each
claim's ``kind`` is one of ``confirmed`` (stated by the company or an official
source), ``reported`` (stated by an outlet citing a named source), ``estimate``
(a third-party analyst or data estimate, never a confirmation), ``statement``
(a company or person's statement about a plan, possibility, intention or survey
result, never labeled ``confirmed``), ``rumor`` (a leak or unnamed source) or
``opinion``. ``origin`` names who produced the claim (the analyst or firm the
source cites, or the company); ``affiliation`` names the organization a person
speaks for when the article states one. When the source does not say who
produced the claim, the extractor stores ``"unstated"`` and the claim is
treated as at most ``reported``. In-game currency amounts must name their
currency (for example "100,000 in-game DMZ Cash") and are never stored as a
bare dollar figure.

A coherence check then keeps every claim honest to the story: each claim's
source must be about the cluster's primary entity (the named entity shared by
the most source headlines). Claims whose source is off-topic are dropped and
logged, so a mixed cluster cannot smuggle another game's figures into the sheet.

Duplicate claims across sources are then merged (:func:`merge_claims`): one
claim per fact, listing every source URL that states it in ``source_urls``,
taking the weakest ``kind`` when sources disagree, and keeping hedge words
(estimated, reportedly, more than, over) in the value.

Each claim's origin is then canonicalized -- case, possessives and leading
titles are stripped, and ``data/origins.json`` maps aliases to one canonical
name ("Alinea", "Alinea Analytics" and "Rhys Elliott of Alinea Analytics" all
become "alinea analytics", a person named alongside a firm counting as the
firm) -- and verified against the text of the claim's own source: an origin the
source never mentions is downgraded to ``"unstated"`` and logged. A person's
claim also keeps the organization they speak for (``affiliation``); that
organization is what the person counts as, so an executive producer and the
studio they work for are one origin, and two origins from the same single
article never count as two.

The story is confirmed through its central claim: the claim that restates the
cluster's seed headline. It is confirmed when a tier-1 source states it, or at
least two independent attributed origins support that same claim; only claims
of kind ``confirmed``/``reported``/``estimate`` count (a rumor, an opinion or a
statement never confirms a story), outlets repeating the same origin count as
one, origins supporting any other claim never count, two origins from the same
single article never count as two, and tier 3 never counts toward confirmation.
When one canonical origin is contained in another from the same set ("alinea
analytics" inside "alinea analytics ltd") they are treated as the same origin.
``allow_single_origin_attributed`` (config flag, default false) additionally
lets a single attributed origin confirm a story. Source text is consumed here
only; it is never handed to the writer.

Output is written to ``data/facts/<id>.json``:

    {
      "id": "<id>",
      "confirmation": {"tier1_sources": 1, "tier3_sources": 0, "origins": [...], "rule": "...", "confirmed": true},
      "sources": [{"source_name", "link", "title", "tier", "owner", "region"}],
      "claims": [{"claim", "value", "source_urls": [...], "origin", "affiliation", "confidence", "kind", "central"}],
      "coherence": {"checked": true, "primary_entities": [...], "canonical_entities": [...], "dropped_claims": [...]},
      "extractor": {"provider", "model", "family"},
      "fingerprint": {"format": 1, "value": "<hash of id + model chain + prompt settings>"}
    }

Only sources that contributed at least one claim appear in ``sources``; a
source that yielded no claim (or whose claims were all dropped) is left out of
the sheet so the writer and the published article never cite it.

When the file already exists and its stored fingerprint still matches the
current one (the cluster id, the enabled "fast" role chain from config.yaml,
the extraction prompt/schema, and the extraction tuning values), the cached
sheet is returned without calling the model; any mismatch -- including a sheet
written before fingerprints existed -- means claims are re-extracted and the
file overwritten, so stale facts are never reused. Bump :data:`PROMPT_VERSION`
when extraction output rules change so cached sheets invalidate automatically.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from decimal import Decimal, InvalidOperation
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional, Iterable

import cluster
import gather
import gates
from ingest import normalize_url
from providers import (
    Generation,
    RunState,
    generate as default_generate,
    load_config,
    DEFAULT_CONFIG_PATH,
)
from json_schema import schema_errors

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "data" / "facts"

MAX_SOURCE_CHARS = 4000
# A claim's text and value must stay short: longer fields are almost always a
# verbatim passage copied from a source, so they are clipped before the sheet is
# saved (PLAN.md principle 3: facts, not source prose).
MAX_FIELD_CHARS = 300
# A verbatim quote stored with a claim is a short evidence span, not a passage:
# the extractor copies the words that state the fact and the words that attribute
# it, and both are clipped so a sheet never carries a long slice of the article.
MAX_QUOTE_CHARS = 300
MAX_ATTRIBUTION_QUOTE_CHARS = 200
EVIDENCE_FIELD_CHARS = 200
# The extractor cites evidence by numbered-sentence pointer instead of copying
# words: a claim names at most this many sentences for its quote and for its
# attribution, and a source offers at most this many numbered body sentences
# (plus S0, the title), so an id can never point past what the prompt showed.
MAX_EVIDENCE_IDS = 3
MAX_EVIDENCE_SENTENCES = 80
# A cited sentence only credits its speaker when the speaker's name sits within
# this many words of an attribution cue; the shortest span around the two
# becomes the claim's attribution quote.
ATTRIBUTION_SPAN_MAX_GAP_WORDS = 12
# Extraction runs once per source; one long article may contribute at most this
# many claims, so it cannot crowd out the story's other sources. Overridable per
# story via `facts.max_claims_per_source` in config.yaml.
MAX_CLAIMS_PER_SOURCE = 15
# Cost control: extraction runs once per source, so a candidate with many
# sources could spend the whole model-call budget on one story. At most this
# many sources per candidate are extracted, chosen by tier first, then one per
# distinct owner, then by text length. Overridable via
# `score.max_sources_per_candidate` in config.yaml.
DEFAULT_MAX_SOURCES_PER_CANDIDATE = 3
# A source that carries more text than this yet produces fewer than
# WARN_MIN_CLAIMS claims is logged with a warning, because that strong of a gap
# usually means the extractor skipped most of what the source says.
WARN_LOW_SOURCE_CHARS = 1500
WARN_MIN_CLAIMS = 3
# Bump when the extraction prompt or the claim schema changes, so previously
# written facts sheets are treated as stale and re-extracted.
PROMPT_VERSION = "facts-v16"


# Claim kinds, weakest to strongest. Merging takes the weakest kind a fact's
# sources disagree on, so an estimate that one source calls an estimate is
# never upgraded to confirmed by another source's wording, and a plan stated as
# a possibility (``statement``) is never upgraded to a confirmed fact.
KIND_STRENGTH: dict[str, int] = {
    "confirmed": 6,
    "reported": 5,
    "estimate": 4,
    "statement": 3,
    "rumor": 2,
    "opinion": 1,
}
ALLOWED_KINDS = tuple(KIND_STRENGTH)

#: What kind of thing a claim's speaker is. ``speaker_type`` is the extractor's
#: own label for the speaker it named: an organization (a company, studio or
#: platform holder), a person, the publishing outlet itself, an unnamed source
#: ("people familiar with the matter"), or ``none`` when the extractor named no
#: speaker at all. Evidence checking uses it to tell a product masquerading as a
#: speaker from a real organization.
SPEAKER_TYPES = ("organization", "person", "outlet", "anonymous", "none")

#: Origin used when a source does not say who produced the claim. A claim with
#: this origin is capped at ``reported`` (requirement: treat as at most reported).
UNSTATED_ORIGIN = "unstated"

#: Hedge words a merged fact must keep in its value. When sources state the same
#: fact with different values, the value carrying the most hedge words wins, so
#: "estimated 168,000" is never flattened to the unhedged "168,000", and a plan
#: hedged as "may", "could" or "not a promise" keeps that hedge.
HEDGE_WORDS = (
    "estimated", "estimate", "estimates", "reportedly", "more than", "over",
    "approximately", "about", "around", "roughly", "nearly", "up to", "at least",
    "could", "may", "might", "possibly", "hopes to", "not a promise",
)

#: Merge scoring keeps its original word list; config.yaml mirrors it as
#: ``facts.merge_hedge_words`` so it can be tuned without touching code.
DEFAULT_MERGE_HEDGE_WORDS = HEDGE_WORDS

#: Words that mark a source sentence as hedged: when a claim's cited quote uses
#: one and the claim's value drops it ("seemingly vanished" extracted as
#: "vanished"), the claim is demoted to rumor. Deliberately narrow: common words
#: such as "over", "up to", "may" or "expected" are not hedges here, otherwise
#: ordinary figures and plans would be demoted. Config:
#: ``facts.rumor_hedge_words``.
DEFAULT_RUMOR_HEDGE_WORDS = (
    "seemingly", "reportedly", "allegedly", "apparently", "supposedly",
    "purportedly", "appears to", "appeared to", "is said to", "are said to",
    "believed to", "rumored", "rumoured",
)


def _config_word_list(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """A lower-cased word list from ``facts.<key>``, longest phrases first."""
    config = load_config().get("facts") or {}
    words = config.get(key)
    if not isinstance(words, list) or not words:
        words = list(default)
    cleaned = [str(word).strip().lower() for word in words if str(word).strip()]
    return tuple(sorted(set(cleaned), key=len, reverse=True))


def _merge_hedge_words() -> tuple[str, ...]:
    return _config_word_list("merge_hedge_words", DEFAULT_MERGE_HEDGE_WORDS)


def _rumor_hedge_words() -> tuple[str, ...]:
    return _config_word_list("rumor_hedge_words", DEFAULT_RUMOR_HEDGE_WORDS)


#: Story-level confirmation is one tier-1 source OR at least two independent
#: attributed origins. Setting `facts.allow_single_origin_attributed` in
#: config.yaml lets a single attributed (named) origin confirm a story instead.
DEFAULT_ALLOW_SINGLE_ORIGIN_ATTRIBUTED = False

#: Origin strings are canonicalized through this small data file: each alias on
#: the left maps to one canonical name on the right ("alinea" -> "Alinea
#: Analytics"). A missing or malformed file is treated as an empty map.
DEFAULT_ORIGIN_ALIASES_PATH = PROJECT_ROOT / "data" / "origins.json"



#: Allowlist of well-known video game organizations (publishers, studios,
#: platform holders, chip makers) from ``data/orgs.json``. Used to keep a
#: company from being mistaken for a product/title and to recognise a
#: first-party announcement. Optional: a missing file yields an empty allowlist
#: and the corporate-suffix and announcement-subject rules still apply.
DEFAULT_ORGS_PATH = PROJECT_ROOT / "data" / "orgs.json"

#: Leading words stripped from an origin before matching, so an article or a
#: role ("the analyst Alinea Analytics") does not split one origin into two.
_ORIGIN_TITLE_WORDS = frozenset({"the", "a", "an", "analyst", "analysts"})
#: Joiners a cue capture can start with when it lands inside a list of names
#: ("Jonathan Nolan, Lisa Joy, and Athena Wickham" -> "and Athena Wickham").
#: They never begin a source's name (Halo / Warcraft, 2026-12-20).
_ORIGIN_LEADING_JOINERS = frozenset({"and", "or", "&", "plus", "while", "but"})

#: A definite or possessive phrase that refers back to an organization already
#: named in the paragraph ("the company", "the studio", "its developer"). Such a
#: phrase is not an anonymous source: the nearest preceding organization is the
#: source it stands for. ("studio" stays a descriptor token so the phrase
#: "sources familiar with the studio's plans" remains anonymous.)
_COREFERENCE_NOUNS = frozenset({
    "company", "companies", "studio", "studios", "developer", "developers",
    "publisher", "publishers", "firm", "firms", "team", "teams",
    "platform holder", "platform holders", "game studio", "game developer",
    "game studios", "game developers",
    # gaming press shorthand: "the dev said" (ARC Raiders, 2026-12-02)
    "dev", "devs",
})
#: Determiners and possessives that may preface a coreference phrase.
_COREFERENCE_LEADERS = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "its", "their",
    "his", "her", "our", "your",
})

#: Document nouns that name a piece of writing, never a source. A cue such as
#: "according to an Epic blog post" names Epic, not the "blog post".
_DOCUMENT_NOUNS = frozenset({
    "post", "posts", "blog", "blogs", "blog post", "blog posts", "statement",
    "statements", "announcement", "announcements", "faq", "spokesperson",
    "spokespeople", "press release", "news release", "release", "releases",
    "thread", "tweet", "email", "report", "article", "piece",
})
#: Product and software words that never name a source on their own.
_NON_SOURCE_TERMS = frozenset({
    "launcher", "wine", "client", "store", "engine", "software", "console",
    "hardware", "platform", "preview", "beta", "app", "tool", "programming",
})
#: Multi-word product names that never name a source on their own.
_NON_SOURCE_PHRASES = frozenset({
    "steam deck", "steam os", "unreal engine", "easy anti cheat",
    "epic games launcher", "source engine",
})
#: Function words that never make a captured phrase a source name.
_FILLER_WORDS = frozenset({
    "has", "have", "had", "did", "does", "do", "is", "are", "was", "were",
    "be", "been", "being", "will", "would", "should", "could", "may", "might",
    "can", "shall", "yet", "still", "just", "even", "only", "also",
    "according", "per", "via", "citing", "said", "says", "say", "stated",
    "states", "noted", "notes", "added", "adds", "reported", "reports",
    "something", "someone", "somebody", "whether", "because", "while", "when",
    "where", "which", "who", "whom", "whose", "this", "that", "these", "those",
    "there", "here", "then", "than", "with", "without", "from", "into", "onto",
    "about", "over", "under", "after", "before", "during", "between", "among",
    "more", "most", "less", "least", "very", "much", "many", "few", "several",
})

#: Claim kinds whose origins may count toward confirmation. A rumor, an opinion
#: or a statement never confirms a story, however many outlets repeat it.
CONFIRMING_KINDS = ("confirmed", "reported", "estimate")

#: Claim kinds a first-party announcement may rest on. Broader than
#: :data:`CONFIRMING_KINDS`: a company's own statement about its plan counts as
#: first party, while a rumor or an opinion never does.
FIRST_PARTY_KINDS = ("confirmed", "statement", "reported")

#: Claim kinds that may corroborate the central fact of another source. A rumor
#: or an opinion never corroborates; whether a corroborating version actually
#: counts toward confirmation still depends on :data:`CONFIRMING_KINDS` and
#: :data:`FIRST_PARTY_KINDS`.
CORROBORATING_KINDS = ("confirmed", "reported", "statement", "estimate")

#: How many independent sources (distinct owners) must each attribute the
#: central claim to an organization before the first-party rule confirms it.
#: Overridable via `facts.min_first_party_sources` in config.yaml.
DEFAULT_MIN_FIRST_PARTY_SOURCES = 2

#: How a story's central fact is confirmed. ``legacy`` is the origin/tier/
#: first-party rule; ``shadow`` lets the legacy verdict decide while computing
#: and storing the evidence verdict beside it; ``evidence`` lets the evidence
#: verdict decide. Overridable via `facts.confirmation_mode` in config.yaml.
CONFIRMATION_MODES = ("legacy", "shadow", "evidence")
DEFAULT_CONFIRMATION_MODE = "shadow"

#: Longest claim label the grouping prompt sends per claim. The grouper only
#: needs enough of the label to tell two facts apart, so a sheet-sized label is
#: clipped rather than sent whole.
GROUPING_LABEL_CHARS = 240

logger = logging.getLogger("gamersxpress.pipeline.facts")

#: Default vocabulary for the closed anonymous-descriptor rule (facts.py). A cue
#: whose origin is built only from these words names no real source -- "sources",
#: "unnamed sources", "people familiar with the matter", "four industry sources".
#: A phrase containing any token outside the vocabulary is a name ("Insider
#: Gaming", "Source Engine", "People Can Fly"), and a name listed in
#: ``data/origins.json`` always counts as named. Extendable through
#: ``facts.anonymous_vocabulary`` in config.yaml.
_DEFAULT_ANONYMOUS_VOCABULARY = frozenset({
    "sources", "source", "insiders", "insider", "officials", "official",
    "people", "person", "persons", "familiar", "matter", "close", "project",
    "plans", "studio", "industry", "unnamed", "anonymous", "unidentified",
    "several", "multiple", "some", "a", "an", "the", "with", "to", "of", "who",
    "requested", "anonymity", "knowledgeable", "aware", "involved", "inside",
    "within", "staff", "employees", "employee",
    "former", "current", "one", "two", "three", "four", "five",
})
# NOTE: bare "company" and "developer" are deliberately not descriptors: a
# definite phrase ("the company", "the developer") is a coreference handled by
# :func:`_is_coreference_phrase`. "studio" stays a descriptor token so "sources
# familiar with the studio's plans" is still anonymous.

#: Default press-release markers: a source whose title or text carries one is a
#: press release or a sponsored post, not an outlet's own reporting. An
#: organization named as the subject of an announcement verb in such a headline
#: ("Acme Games announces ...") is the announcer of its own news and needs no
#: explicit attribution quote. Extendable through
#: ``facts.press_release_markers`` in config.yaml.
_DEFAULT_PRESS_RELEASE_MARKERS = ("(PR)", "PR:", "Press Release", "Sponsored")

#: Absence markers (pipeline/facts.py). A claim whose value or label says the
#: subject has *not* disclosed something -- "Activision hasn't revealed an exact
#: time" -- is the outlet's own report of an absence, never a statement by the
#: subject. Each marker must be followed within
#: :data:`DEFAULT_ABSENCE_MAX_GAP_WORDS` words by a disclosure word to mark the
#: claim. Extendable through ``facts.absence_patterns`` in config.yaml.
_DEFAULT_ABSENCE_PATTERNS = (
    "hasn't", "has not", "have not", "haven't", "didn't", "did not",
    "not yet", "no official", "no word",
)
#: Disclosure words that, within a few words of an absence marker, complete the
#: absence ("hasn't revealed", "not yet confirmed", "no official info").
#: Extendable through ``facts.absence_disclosure_words`` in config.yaml.
_DEFAULT_ABSENCE_DISCLOSURE_WORDS = (
    "revealed", "announced", "confirmed", "said", "stated", "commented",
    "disclosed", "shared", "detailed", "released", "info", "information", "word",
)
#: How many words may separate an absence marker from its disclosure word.
#: Overridable through ``facts.absence_max_gap_words`` in config.yaml.
DEFAULT_ABSENCE_MAX_GAP_WORDS = 4

#: Attribution cues (pipeline/facts.py). A claim's ``attribution_quote`` must
#: carry one of these cues, name its speaker and stay affirmative to credit
#: that speaker; an attribution that sits inside the claim's own sentence is
#: accepted. Extendable through ``facts.attribution_cues`` in config.yaml.
_DEFAULT_ATTRIBUTION_CUES = (
    "said", "says", "stated", "announced", "confirmed", "revealed",
    "according to", "told", "wrote", "posted", "claims", "reports",
    "noted", "explained", "added", "in a statement", "in a blog post",
    "unveiled", "detailed", "shared",
    # Present tense and perfect forms of the same verbs: outlets that write
    # "Collum writes" or "has written" attribute as surely as "wrote".
    # "announces", "confirms" and "reveals" stay out on purpose: in a headline
    # they belong to the headline-announcement mode, which credits them only
    # on a tier-1 or press-release source.
    "writes", "written", "adds", "tells", "explains",
    # Reporting verbs that credit a statement to its speaker.
    "clarifies", "clarified", "concedes", "conceded", "admits", "admitted",
    "acknowledges", "acknowledged", "insists", "insisted", "warns", "warned",
)

_ANONYMOUS_VOCABULARY_CACHE: tuple[tuple[int, int] | None, frozenset[str]] | None = None
_PRESS_RELEASE_MARKERS_CACHE: tuple[tuple[int, int] | None, tuple[str, ...]] | None = None
_ABSENCE_CONFIG_CACHE: tuple[tuple[int, int] | None, tuple[tuple[str, ...], tuple[str, ...], int]] | None = None
_ATTRIBUTION_CUES_CACHE: tuple[tuple[int, int] | None, tuple[str, ...]] | None = None


def anonymous_vocabulary() -> frozenset[str]:
    """The anonymous-descriptor vocabulary: the code defaults plus config.

    A cue phrase is anonymous only when every one of its tokens is in this set,
    so extending ``facts.anonymous_vocabulary`` in config.yaml can teach the
    pipeline a new anonymous descriptor ("a well-placed source" -> "well",
    "placed"). Cached against the config file's size and mtime.
    """
    global _ANONYMOUS_VOCABULARY_CACHE
    resolved = DEFAULT_CONFIG_PATH
    try:
        stat = Path(resolved).stat()
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        signature = None
    if _ANONYMOUS_VOCABULARY_CACHE is not None and _ANONYMOUS_VOCABULARY_CACHE[0] == signature:
        return _ANONYMOUS_VOCABULARY_CACHE[1]
    entries = (load_config().get("facts") or {}).get("anonymous_vocabulary") or []
    words = set(_DEFAULT_ANONYMOUS_VOCABULARY)
    for entry in entries:
        for word in re.split(r"\s+", _strip_possessive(str(entry).lower())):
            token = re.sub(r"[^a-z0-9]+", "", word)
            if token:
                words.add(token)
    result = frozenset(words)
    _ANONYMOUS_VOCABULARY_CACHE = (signature, result)
    return result


def press_release_markers() -> tuple[str, ...]:
    """The press-release markers: the code defaults plus config additions.

    A source whose title or text carries one of these marks a press release or a
    sponsored post, so an organization named as the subject of an announcement
    verb in the headline may be trusted as the announcer of its own news. Config
    entries in ``facts.press_release_markers`` extend the defaults. Cached
    against the config file's size and mtime.
    """
    global _PRESS_RELEASE_MARKERS_CACHE
    resolved = DEFAULT_CONFIG_PATH
    try:
        stat = Path(resolved).stat()
        signature = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        signature = None
    if _PRESS_RELEASE_MARKERS_CACHE is not None and _PRESS_RELEASE_MARKERS_CACHE[0] == signature:
        return _PRESS_RELEASE_MARKERS_CACHE[1]
    entries = (load_config().get("facts") or {}).get("press_release_markers") or []
    markers = list(_DEFAULT_PRESS_RELEASE_MARKERS)
    for entry in entries:
        text = str(entry).strip()
        if text and text not in markers:
            markers.append(text)
    result = tuple(markers)
    _PRESS_RELEASE_MARKERS_CACHE = (signature, result)
    return result


def _config_signature() -> tuple[int, int] | None:
    """The config file's (mtime_ns, size), or ``None`` when it cannot be read."""
    try:
        stat = Path(DEFAULT_CONFIG_PATH).stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def absence_config() -> tuple[tuple[str, ...], tuple[str, ...], int]:
    """``(markers, disclosure_words, max_gap_words)`` for the absence rule.

    ``facts.absence_patterns`` and ``facts.absence_disclosure_words`` extend the
    code defaults; ``facts.absence_max_gap_words`` sets how many words may sit
    between a marker and its disclosure word. Cached against the config file's
    size and mtime.
    """
    global _ABSENCE_CONFIG_CACHE
    signature = _config_signature()
    if _ABSENCE_CONFIG_CACHE is not None and _ABSENCE_CONFIG_CACHE[0] == signature:
        return _ABSENCE_CONFIG_CACHE[1]
    facts = load_config().get("facts") or {}
    markers = list(_DEFAULT_ABSENCE_PATTERNS)
    for entry in facts.get("absence_patterns") or []:
        text = str(entry).strip()
        if text and text not in markers:
            markers.append(text)
    disclosures = list(_DEFAULT_ABSENCE_DISCLOSURE_WORDS)
    for entry in facts.get("absence_disclosure_words") or []:
        text = str(entry).strip()
        if text and text not in disclosures:
            disclosures.append(text)
    try:
        gap = int(facts.get("absence_max_gap_words", DEFAULT_ABSENCE_MAX_GAP_WORDS))
    except (TypeError, ValueError):
        gap = DEFAULT_ABSENCE_MAX_GAP_WORDS
    gap = max(0, gap)
    result = (tuple(markers), tuple(disclosures), gap)
    _ABSENCE_CONFIG_CACHE = (signature, result)
    return result


def attribution_cues() -> tuple[str, ...]:
    """The attribution cues: the code defaults plus config additions.

    A claim's ``attribution_quote`` must carry one of these to credit its
    speaker. Config entries in ``facts.attribution_cues`` extend the defaults.
    Cached against the config file's size and mtime.
    """
    global _ATTRIBUTION_CUES_CACHE
    signature = _config_signature()
    if _ATTRIBUTION_CUES_CACHE is not None and _ATTRIBUTION_CUES_CACHE[0] == signature:
        return _ATTRIBUTION_CUES_CACHE[1]
    entries = (load_config().get("facts") or {}).get("attribution_cues") or []
    cues = list(_DEFAULT_ATTRIBUTION_CUES)
    for entry in entries:
        text = str(entry).strip().lower()
        if text and text not in cues:
            cues.append(text)
    result = tuple(cues)
    _ATTRIBUTION_CUES_CACHE = (signature, result)
    return result


CLAIM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "value": {"type": "string"},
                    "source_url": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    "origin": {"type": "string"},
                    "affiliation": {"type": "string"},
                    "kind": {"type": "string", "enum": list(KIND_STRENGTH)},
                    # Evidence is cited by numbered-sentence pointer: the ids
                    # of the sentences stating the fact and of those attributing
                    # it (S0 is the title; the size caps are enforced in code,
                    # not by keywords every strict provider supports).
                    "quote_ids": {"type": "array", "items": {"type": "integer"}},
                    "attribution_ids": {"type": "array", "items": {"type": "integer"}},
                    "speaker": {"type": "string"},
                    "speaker_type": {"type": "string", "enum": list(SPEAKER_TYPES)},
                },
                "required": [
                    "claim",
                    "value",
                    "source_url",
                    "confidence",
                    "origin",
                    "affiliation",
                    "kind",
                    "quote_ids",
                    "attribution_ids",
                    "speaker",
                    "speaker_type",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["claims"],
    "additionalProperties": False,
}


#: What the grouping call returns: each group names the ids of the claims that
#: state one fact. Every property is strict (Groq/OpenAI reject a json_schema
#: unless every object lists all its properties and forbids extras).
GROUPING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["ids"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["groups"],
    "additionalProperties": False,
}

SYSTEM_INSTRUCTION = (
    "You are a news-room fact extractor, working one article at a time. From "
    "the single article text below, extract every distinct fact about the "
    "story's subject: the features, mechanics, modes, dates, prices, "
    "platforms, requirements and named quotes the text states. Do not stop "
    "early because the article is long: extract every distinct fact, up to the "
    "per-source limit given with the article. Never invent facts, values, or "
    "URLs; write only what the text actually says.\n"
    "Always extract the headline's central claim as one of the claims, even "
    "when the body states other facts first.\n"
    "Return each fact as an object with: claim (a short statement), value (the "
    "concrete value or a one-line summary), source_url (the exact URL given "
    "for this source), confidence (0 to 1), origin, affiliation, kind, "
    "quote_ids, attribution_ids, speaker, and speaker_type.\n"
    "One fact per claim. A sentence or headline joined by but, and, while, although or a dash is split into separate claims when the parts are different facts, and an attribution governs only the clause it belongs to.\n"
    "Hedge words: copy a hedge word that governs the claim from the source sentence into the value when present.\n"
    "origin names who produced the claim: the company or official source, or "
    "the analyst or firm the article cites (for example 'Sony', 'Sensor "
    "Tower'). When the article does not say who produced the claim, set origin "
    "to 'unstated'.\n"
    "affiliation names the organization a person speaks for, when the article "
    "states one (for example 'Embark Studios' for that studio's executive "
    "producer). Always include the affiliation field in every claim: when the "
    "origin is a company itself, or the article names no organization, set "
    "affiliation to an empty string \"\" (never omit the key).\n"
    "Evidence is cited by numbered sentence, never copied: the article text "
    "below is numbered S0, S1, ... where S0 is the headline (the TITLE line) "
    "and S1 onward are the article's sentences in order. quote_ids lists the "
    "numbers of the sentences that state the fact, in the order they appear and "
    "at most three (for example [3, 4] cites S3 and S4); quote_ids cites body "
    "sentences, S1 onward. The one exception is a claim that only restates the "
    "headline and states nothing else: it cites the headline alone as [0]. Never "
    "cite 0 together with body sentences and never cite the headline for a "
    "detail claim. "
    "attribution_ids lists the numbers of the sentences that attribute the "
    "fact to its speaker; cite a sentence there only when it actually names "
    "that speaker with an attribution cue (for example 'said', 'announced', "
    "'according to'), and never cite an attribution sentence that does not "
    "name its speaker with a cue. When a claim is a detail of an announcement "
    "that an earlier sentence attributes to the speaker (for example 'Rebel "
    "Wolves has announced that the next update will introduce ...'), cite "
    "that earlier sentence in attribution_ids while the claim's own sentence "
    "stays in quote_ids. Never cite a number that is not given in the "
    "numbered text, never cite a "
    "sentence for a different fact, and use an empty list [] when there is "
    "nothing to cite -- when the text states no words for the fact, names no "
    "speaker for it, or you are unsure. When a sentence names its source "
    "inside itself (for example 'Rebel Wolves has confirmed that ...', 'Devs X "
    "claim to ...', 'according to Y'), cite that sentence in both quote_ids "
    "and attribution_ids and set speaker to the named source. When the article "
    "is a company's own press release or a post on a company's own site that "
    "states the fact in the company's own voice, set speaker to that company "
    "and speaker_type to 'organization' and cite the headline (S0) in "
    "attribution_ids only -- never in quote_ids -- or the "
    "sentence that names the company as the announcer in attribution_ids (for "
    "example 'Acme Games announces ...'). speaker is the person, organization "
    "or outlet the fact is attributed to, spelled as the text does; when the "
    "text attributes it to a pronoun or a common noun ('the company', 'the "
    "studio'), resolve that to the organization the text named. When an "
    "outlet reports a fact without attributing it to anyone, leave speaker "
    "empty, set speaker_type to 'none' and use [] for both id lists. "
    "A speaker is never the game, product or platform the story is about: never "
    "set speaker to a game title or a console. Only a person, an organization "
    "or the outlet itself can be a speaker. "
    "speaker_type is exactly one of "
    "'organization' (a company, studio or platform holder), 'person', 'outlet' "
    "(the publishing site itself), 'anonymous' (an unnamed source such as "
    "'people familiar with the matter') or 'none'. Use 'none' and empty lists "
    "[] for quote_ids and attribution_ids, and an empty string \"\" for "
    "speaker, only when the text gives no such sentences; never omit the "
    "keys.\n"
    "kind is exactly one of: 'confirmed' (the company or an official source "
    "states it, with a named origin), 'reported' (an outlet citing a named "
    "source), 'estimate' (a third-party analyst or data estimate; never label "
    "an estimate 'confirmed'), 'statement' (a company or person's statement "
    "about a plan, possibility, intention or survey result; never label a "
    "statement 'confirmed'), 'rumor' (a leak or unnamed source), or 'opinion' "
    "(a writer's or source's judgement). origin 'unstated' caps a claim at "
    "'reported'.\n"
    "Keep hedge words (estimated, reportedly, more than, over, could, may, "
    "might, possibly, hopes to, not a promise) in the value. " 
    "For percentages and overlap or audience figures, state the exact "
    "relationship in words (for example 'overlap with players of X'), never a "
    "vague phrase. Any in-game currency amount must name the currency (for "
    "example '100,000 in-game DMZ Cash'), never appear as a bare dollar figure.\n"
    "Write every date as an absolute calendar date, never a relative time word: "
    "convert 'today', 'tonight', 'now', 'currently', 'out now', 'this week', "
    "'this weekend', 'yesterday', 'tomorrow', 'recently', 'soon' and 'next week' "
    "to the calendar date the article supports (using its publication date when "
    "given). Write each date in the form 'November 2, 2026' (month name, day, "
    "four-digit year), never as '2026-11-02' and never with a zero-padded day. "
    "A value must not claim more than the article states: keep the exact "
    "figures, names and dates the text gives, and never add words of your own "
    "such as 'full', 'complete', 'all', 'every', 'only' or 'official' unless the "
    "text uses them.\n"
    "A claim label must not add a contrast the article never states: do not write "
    "'and not', 'but not', 'rather than' or 'instead of' unless the article "
    "itself states that contrast.\n"
    "When the article is a company's own post and names a byline (for example "
    "'I'm [Name], [role] at [Company]'), attribute statements and explanations to "
    "that named person and use the company they name as the affiliation; never "
    "set the affiliation to the publishing outlet and never leave a bylined "
    "claim's origin 'unstated'.\n"
    "A named person describing a plan, possibility, intention, design decision or "
    "reason is a 'statement' attributed to that person (kind 'statement', origin "
    "the speaker), never 'confirmed'; a company's own post describing features, "
    "mechanics or a roster it is shipping is 'confirmed' and must carry the "
    "publisher or named speaker as its origin."
)





#: The grouping call's instruction. It sees only claim ids, source ids and
#: labels -- never a source body -- and returns groups of ids that state one
#: fact, so the code can confirm a story from independent sources that agree.
GROUPING_INSTRUCTION = (
    "You are a news-room fact grouper. You are given a list of extracted claims "
    "from several outlets covering one story. Each line names the claim id, the "
    "id of the source it came from and its label.\n"
    "Group together only the claims that state the SAME fact: the same "
    "happening, the same subject and the same specifics. Never merge two "
    "different facts, even when they are about the same game or company: a "
    "sales milestone and a round of layoffs are different facts, and a launch "
    "date and a price are different facts.\n"
    "Return every group as {\"ids\": [claim id, ...]}. Put each claim id in at "
    "most one group. Leave a claim out of every group when no other claim states "
    "the same fact. A fact that only one source states forms no group.\n"
    "Return JSON: {\"groups\": [{\"ids\": [\"<id>\", \"<id>\"]}]}."
)


RESTATEMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
    "required": ["ids"],
    "additionalProperties": False,
}

RESTATEMENT_INSTRUCTION = (
    "You are a news-room fact checker. One outlet's claim is the central fact of "
    "a story. Other outlets' claims are listed below, each already backed by a "
    "named speaker. Return the ids of the candidates that state the SAME fact as "
    "the central claim: the same happening, announcement or statement, even when "
    "it is worded differently or reported through a different channel (a memo, "
    "a statement, a post, a quote).\n"
    "A candidate that is related but states a different fact does not count: a "
    "different date, number, feature, reaction, background detail or "
    "consequence is a different fact. When you are not sure, leave the "
    "candidate out.\n"
    "A claim that only says who revealed, reported or posted something, or where "
    "it was shown (a livestream, an interview, a post, a memo), does not state the "
    "fact; it counts only when its sentence also says what was revealed.\n"
    "Each claim is shown with its label and, after \"sentence:\", the sentence of "
    "the article it comes from; judge by what the sentences say.\n"
    "Example: \"Acme confirmed a sequel is in development\" and \"Acme is making a "
    "sequel, the company confirmed\" are the SAME fact. \"Acme confirmed a sequel "
    "is in development\" and \"Acme confirmed the sequel launches in 2027\" are "
    "DIFFERENT facts: one is about development, the other about a launch date.\n"
    "Return JSON: {\"ids\": [\"<id>\"]}, with an empty list when none match."
)

#: How much of a claim's cited sentence the restatement prompt shows.
RESTATEMENT_SENTENCE_CHARS = 240


def _extraction_chain() -> list[dict]:
    """The enabled 'fast' role entries from config.yaml: they pick the extractor.

    This is what actually changes which model extracts claims, so a config edit
    must invalidate already-written facts sheets.
    """
    roles = load_config().get("roles") or {}
    return [
        {"provider": entry.get("provider"), "model": entry.get("model"), "family": entry.get("family")}
        for entry in (roles.get("fast") or [])
        if entry.get("enabled", True)
    ]


class FactsError(Exception):
    """The model output did not match the claim schema; the story is dropped."""


class UnconfirmedStory(Exception):
    """Not enough independent sources; the story must not be published.

    ``budget_truncated`` marks the special case where the run's model-call
    budget stopped extraction before every selected source was read, so the
    verdict is an artifact of the budget, not of the story's coverage. The run
    reports such a candidate as incomplete without remembering it as a failed
    story, so the same cluster is eligible again on the next run.
    """

    def __init__(self, *args: object, budget_truncated: bool = False) -> None:
        super().__init__(*args)
        self.budget_truncated = bool(budget_truncated)


def _numbered_sentences(text: object, title: object = None) -> list[str]:
    """The citable sentences of one source: S0 (the title) and the body's.

    The body is split with the same splitter the prose measure uses
    (:func:`gather._split_sentences`) and truncated to the extraction limit
    first, so every sentence a claim may cite is a verbatim slice of what the
    prompt showed the model. S0 is always the title (empty when the source has
    none) and the body contributes at most :data:`MAX_EVIDENCE_SENTENCES`
    sentences, so the ids stay inside the numbering the prompt printed. A body
    sentence that repeats the headline after
    :func:`_grounding_normalize` (a page header) is dropped: S0 already cites
    those words, and the copy would make them citeable under two ids.
    """
    sentences = [str(title or "").strip()]
    heading = _grounding_normalize(sentences[0])
    body = str(text or "")[:MAX_SOURCE_CHARS]
    for sentence in gather._split_sentences(body):
        sentence = sentence.strip()
        if not sentence:
            continue
        if heading and _grounding_normalize(sentence) == heading:
            continue
        sentences.append(sentence)
        if len(sentences) > MAX_EVIDENCE_SENTENCES:
            break
    return sentences


def _sentence_paragraphs(text: object, sentences: list[str]) -> list[int]:
    """The paragraph each citable sentence sits in, aligned with ``sentences``.

    Paragraphs are the blank-line blocks of the same truncated body
    :func:`_numbered_sentences` splits, numbered from 0; S0 (the title) is -1.
    The walk reuses the splitter's own break rules
    (:data:`gather._SENTENCE_BREAK_RE` and :data:`gather._ABBREVIATIONS`) and
    records where each sentence starts, so index i names the same sentence in
    both lists.
    """
    paragraphs = [-1]
    body = str(text or "")[:MAX_SOURCE_CHARS]
    heading = _grounding_normalize(sentences[0] if sentences else "")
    breaks = [match.start() for match in re.finditer(r"\n\s*\n", body)]
    start = 0
    for match in gather._SENTENCE_BREAK_RE.finditer(body):
        if len(paragraphs) >= len(sentences):
            return paragraphs
        if body[match.start()] == "." and body[:match.start()].split():
            if body[:match.start()].split()[-1].lower() in gather._ABBREVIATIONS:
                continue
        sentence = body[start:match.end()].strip()
        # Count the paragraph breaks before the sentence's first word, not
        # before its leading whitespace (which sits on the break itself).
        content = body[start:].lstrip()
        sentence_start = len(body) - len(content)
        start = match.end()
        if not sentence or (heading and _grounding_normalize(sentence) == heading):
            continue
        paragraphs.append(sum(1 for boundary in breaks if boundary < sentence_start))
    tail = body[start:].strip()
    if len(paragraphs) < len(sentences) and tail:
        if not heading or _grounding_normalize(tail) != heading:
            content = body[start:].lstrip()
            paragraphs.append(
                sum(1 for boundary in breaks if boundary < len(body) - len(content))
            )
    return paragraphs


def build_prompt(
    id: str,
    source: dict,
    *,
    max_claims: int = MAX_CLAIMS_PER_SOURCE,
    published: object = None,
) -> str:
    """Build the extraction prompt for ONE source (one model call per source)."""
    parts = [SYSTEM_INSTRUCTION, "", f"Story ID: {id}", ""]
    parts.append(
        f"SOURCE: {source['source_name']} "
        f"(tier {source['tier']}, owner {source['owner']}, region {source['region']})"
    )
    parts.append(f"URL: {source['link']}")
    date = _as_date(published) or _relative_anchor(source)
    if date:
        parts.append(f"PUBLISHED: {_MONTH_NAMES[date.month]} {date.day}, {date.year}")
    if source.get("title") and str(source["title"]).strip():
        parts.append(f"TITLE: {source['title']}")
    parts.append(
        f"Extract up to {max_claims} distinct facts from the text below, always "
        f"including the headline's central claim; every claim's source_url must "
        f"be exactly {source['link']}."
    )
    text = (source.get("text") or "").strip()
    if text:
        # The article's sentences, numbered S0 (the title) onward: a claim
        # cites these numbers in quote_ids/attribution_ids and the code copies
        # the cited sentences verbatim, so the model never transcribes a quote.
        parts.append("SENTENCES:")
        for index, sentence in enumerate(_numbered_sentences(text, source.get("title"))):
            parts.append(f"S{index}: {sentence}")
    else:
        parts.append("TEXT: (no text available)")
    return "\n".join(parts)


def build_grouping_prompt(items: list[dict]) -> str:
    """Build the grouping prompt from claim ids, source ids and labels only.

    The grouper never sees a source body: it is given one line per claim with
    the claim's id, the id of the source it came from and its clipped label, so
    two outlets restating one fact can be grouped without another look at the
    articles.
    """
    parts = [GROUPING_INSTRUCTION, "", "CLAIMS:"]
    for item in items:
        claim = item.get("claim") or {}
        label = f"{claim.get('claim', '')} {claim.get('value', '')}"
        parts.append(
            f"- {item['id']} | {item['source_id']} | "
            f"{_clip_field(label, GROUPING_LABEL_CHARS)}"
        )
    return "\n".join(parts)


def parse_groups(value: Any) -> list[list[str]]:
    """The id groups of a grouping response, or raise on a malformed shape."""
    errors = schema_errors(value, GROUPING_SCHEMA)
    if errors:
        raise FactsError("; ".join(errors))
    return [
        [str(identifier) for identifier in group.get("ids") or []]
        for group in value.get("groups") or []
        if isinstance(group, dict)
    ]


def extract_claims(
    id: str,
    source: dict,
    *,
    max_claims: int = MAX_CLAIMS_PER_SOURCE,
    generate: Callable[..., Generation] = default_generate,
    run_state: RunState | None = None,
    **kwargs: Any,
) -> Generation:
    """Run the 'fast' role on a single source, returning its Generation."""
    prompt = build_prompt(id, source, max_claims=max_claims)
    return generate("fast", prompt, json_schema=CLAIM_SCHEMA, run_state=run_state, **kwargs)


def _clip_field(text: str, limit: int = MAX_FIELD_CHARS) -> str:
    """Keep claim text and values short so a sheet never stores a long passage."""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip()


def _sentence_ids(value: object) -> list[int]:
    """The sentence ids kept from ``value``: non-negative integers, at most
    :data:`MAX_EVIDENCE_IDS`, duplicates dropped in order of appearance.

    A model that answers a number as a string, cites the same sentence twice
    or invents a negative index never fails the schema for it: the bad
    entries are dropped and the rest are cited as given. Whether an id names
    an existing sentence is decided later, where the source is at hand.
    """
    ids: list[int] = []
    for entry in value if isinstance(value, list) else []:
        if isinstance(entry, bool) or not isinstance(entry, int):
            continue
        if entry < 0 or entry in ids:
            continue
        ids.append(entry)
        if len(ids) >= MAX_EVIDENCE_IDS:
            break
    return ids


def _legacy_quotes(data: Any) -> list[tuple[str, str]]:
    """Each claim's literal ``quote``/``attribution_quote``, in claim order.

    Claims written before evidence was cited by sentence id carry their quote
    as text (an older sheet read back, or an older caller of
    :func:`validate_claims`). Those fields are not part of the strict schema,
    so they travel beside it and are re-attached, clipped, by
    :func:`validate_claims`.
    """
    claims = data.get("claims") if isinstance(data, dict) else None
    if not isinstance(claims, list):
        return []
    return [
        (
            str(claim.get("quote") or "").strip(),
            str(claim.get("attribution_quote") or "").strip(),
        )
        if isinstance(claim, dict)
        else ("", "")
        for claim in claims
    ]


def _with_claim_defaults(data: Any) -> Any:
    """Return ``data`` with the strict string keys filled in when omitted.

    Strict JSON schemas (Groq, OpenAI) require every property to appear in
    ``required``, so the extraction prompt always returns ``quote_ids``,
    ``attribution_ids``, ``affiliation``, ``speaker`` and ``speaker_type`` and
    uses ``[]`` (or ``""`` / ``"none"`` as appropriate) when there is none,
    coercing a ``speaker_type`` outside :data:`SPEAKER_TYPES` to ``"none"``.
    Sentence ids are cleaned here (integers only, at most
    :data:`MAX_EVIDENCE_IDS`, duplicates dropped) so a stray string id never
    fails schema validation, and an older caller's literal ``quote`` /
    ``attribution_quote`` fields (remembered by :func:`_legacy_quotes` in
    :func:`validate_claims`) are removed from the strict payload. This keeps
    our own reader tolerant of an output that nevertheless omits a key -- the
    empty value and a missing key are the same -- or misspells the type, and of an
    older sheet written before evidence was cited by id. Anything not shaped like a claims payload is
    returned untouched and left to :func:`schema_errors` to reject.
    """
    if not isinstance(data, dict):
        return data
    claims = data.get("claims")
    if not isinstance(claims, list):
        return data
    normalized: list[Any] = []
    for claim in claims:
        if not isinstance(claim, dict):
            normalized.append(claim)
            continue
        item = dict(claim)
        item.pop("quote", None)
        item.pop("attribution_quote", None)
        item["affiliation"] = claim.get("affiliation", "")
        item["quote_ids"] = _sentence_ids(claim.get("quote_ids"))
        item["attribution_ids"] = _sentence_ids(claim.get("attribution_ids"))
        item["speaker"] = claim.get("speaker", "")
        item["speaker_type"] = _normalize_speaker_type(claim.get("speaker_type"))
        normalized.append(item)
    return {**data, "claims": normalized}


def validate_claims(data: Any, *, source_url: str | None = None) -> list[dict]:
    """Validate the model output against CLAIM_SCHEMA and return the claims.

    ``claim`` and ``value`` are clipped to :data:`MAX_FIELD_CHARS` so a facts
    sheet never holds a long verbatim passage copied from a source article.
    ``origin`` is normalized (trimmed, lowercased; empty becomes
    :data:`UNSTATED_ORIGIN`), ``affiliation`` is normalized (trimmed,
    lowercased; empty stays empty), and a claim whose origin is ``unstated`` is
    capped at ``reported`` because an unattributed claim is never confirmed and
    never an estimate (requirement: treat an unstated origin as at most
    reported).

    ``source_url`` overrides every claim's ``source_url`` with the URL of the
    extraction call that produced it: the model is asked to echo the source URL
    but a misspelled or truncated one must never reach the sheet, so the code
    sets it. Without an override the model's URL is kept and must be http(s).

    The evidence fields are handled differently: the model cites its evidence
    by sentence id (``quote_ids`` / ``attribution_ids``, kept as cleaned
    integer lists), while the literal ``quote`` / ``attribution_quote`` fields
    of an older sheet or caller ride along unchanged -- trimmed and clipped to
    :data:`MAX_QUOTE_CHARS` / :data:`MAX_ATTRIBUTION_QUOTE_CHARS` -- and become
    the claim's evidence when it cites no ids. ``speaker`` is trimmed, and
    ``speaker_type`` falls back to ``"none"`` when it is not one of
    :data:`SPEAKER_TYPES`. Nothing here is lowercased: the quotes are matched
    case-insensitively by :func:`verify_evidence`, which normalizes both sides.

    A missing ``affiliation`` (or evidence) key is treated exactly like an empty
    string before validation, so a model that omits the (now strictly required)
    keys still yields a valid claim.
    """
    legacy = _legacy_quotes(data)
    data = _with_claim_defaults(data)
    errors = schema_errors(data, CLAIM_SCHEMA)
    if errors:
        raise FactsError("; ".join(errors))
    claims = data["claims"]
    override = str(source_url).strip() if source_url else None
    clipped: list[dict] = []
    for index, claim in enumerate(claims):
        url = override or claim["source_url"]
        if not re.match(r"^https?://", url):
            raise FactsError(f"claims[{index}].source_url must be an http(s) URL: {url!r}")
        origin = _normalize_origin(claim.get("origin"))
        kind = claim["kind"]
        if origin == UNSTATED_ORIGIN and kind in ("confirmed", "estimate"):
            kind = "reported"
        legacy_quote, legacy_attribution = legacy[index]
        clipped.append(
            _normalize_absence_claim(
                {
                    **claim,
                    "source_url": url,
                    "claim": _clip_field(claim["claim"]),
                    "value": _clip_field(claim["value"]),
                    "origin": origin,
                    "affiliation": _normalize_affiliation(claim.get("affiliation")),
                    "kind": kind,
                    "quote": _clip_field(legacy_quote, MAX_QUOTE_CHARS),
                    "attribution_quote": _clip_field(
                        legacy_attribution, MAX_ATTRIBUTION_QUOTE_CHARS
                    ),
                    "speaker": str(claim.get("speaker") or "").strip(),
                    "speaker_type": _normalize_speaker_type(claim.get("speaker_type")),
                    "quote_ids": list(claim.get("quote_ids") or []),
                    "attribution_ids": list(claim.get("attribution_ids") or []),
                }
            )
        )
    return clipped


def _normalize_speaker_type(value: object) -> str:
    """A ``speaker_type`` in :data:`SPEAKER_TYPES`, or ``"none"`` when unknown."""
    token = str(value or "").strip().lower()
    return token if token in SPEAKER_TYPES else "none"


def _normalize_origin(origin: object) -> str:
    value = str(origin or "").strip().lower()
    return value or UNSTATED_ORIGIN


def _normalize_affiliation(affiliation: object) -> str:
    value = str(affiliation or "").strip().lower()
    return value if value != UNSTATED_ORIGIN else ""


# --- relative time: absolutize before a claim can be trusted ------------------

#: Relative-time words a claim must never keep: a page that says "runs today"
#: goes stale the moment it is read. Overridable via ``facts.relative_time_words``
#: in config.yaml; defaults keep the code usable without the config.
DEFAULT_RELATIVE_TIME_WORDS = (
    "today", "tonight", "now", "currently", "this week", "this weekend",
    "yesterday", "tomorrow", "recently", "soon", "next week", "out now",
)

_MONTH_NAMES = (
    "", "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)

#: ``published`` values are normally a date or an ISO datetime; parse either.
_DATE_PREFIX_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_LINK_DATE_RE = re.compile(r"/(\d{4})/(\d{2})/(\d{2})(?:/|$)")


def _relative_time_words() -> tuple[str, ...]:
    """The configured relative-time words, longest first for greedy matching."""
    config = load_config().get("facts") or {}
    words = config.get("relative_time_words")
    if not isinstance(words, list) or not words:
        words = list(DEFAULT_RELATIVE_TIME_WORDS)
    cleaned = [str(word).strip().lower() for word in words if str(word).strip()]
    return tuple(sorted(set(cleaned), key=len, reverse=True))


def _as_date(value: object) -> Optional[dt.date]:
    """Parse a date or ISO datetime string into a :class:`datetime.date`."""
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    match = _DATE_PREFIX_RE.match(str(value or "").strip())
    if not match:
        return None
    try:
        return dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _source_url_date(source: dict) -> Optional[dt.date]:
    """The date a source's URL path states (``/2026/10/07/``), else ``None``.

    Prefers the ``url_date`` field the gather stage derived from the final URL
    after redirects; falls back to reading the date out of the item's ``link`` so
    sheets built before that field existed still work.
    """
    from_field = _as_date(source.get("url_date"))
    if from_field:
        return from_field
    match = _LINK_DATE_RE.search(str(source.get("link") or ""))
    if not match:
        return None
    try:
        return dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _source_feed_date(source: dict) -> Optional[dt.date]:
    """The date a source's feed ``published`` field states, else ``None``."""
    return _as_date(source.get("published"))


def _source_anchors(source: dict) -> list[dt.date]:
    """Both publication anchors for a source, distinct, URL date first."""
    anchors: list[dt.date] = []
    for date in (_source_url_date(source), _source_feed_date(source)):
        if date is not None and date not in anchors:
            anchors.append(date)
    return anchors


def _relative_anchor(source: dict) -> Optional[dt.date]:
    """The date to absolutize a claim from: the URL date, else the feed date.

    A dated URL (``/2026/10/07/``) is a page's own publication date; a feed's
    ``published`` can instead be an "updated" or crawl time, so it is only the
    fallback.
    """
    return _source_url_date(source) or _source_feed_date(source)


#: Words that already introduce a date: "from today" must become "from <date>",
#: never "from on <date>".
_DATE_PREPOSITIONS = (
    "as of", "from", "on", "until", "till", "through", "by", "after", "before",
)
_IDIOM_TO_BE_RE = re.compile(r"\b(?:is|are|was|were|be|been|being)\b", re.I)
_DATE_PREP_PATTERN = re.compile(r"(?<!\w)(?:as of|from|on|until|till|through|by|after|before)(?!\w)\s*$", re.I)


def _follows_date_preposition(text: str, match: re.Match) -> bool:
    """True when the matched phrase follows a date preposition ("from today")."""
    prefix = text[: match.start()].rstrip().lower()
    return bool(_DATE_PREP_PATTERN.search(prefix))



#: Idioms built on "now" that are not statements about when something happened.
#: Each maps to wording without a relative-time word, so "now" is never read as
#: the post date ("pop up now and then" is not "pop up as of October 19, 2026
#: and then"). The replacement keeps the sentence's meaning.
_TIME_IDIOMS: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"\bevery now and (?:then|again)\b", re.IGNORECASE), "occasionally"),
    (re.compile(r"\bnow and (?:then|again)\b", re.IGNORECASE), "occasionally"),
    (re.compile(r"\bfor now\b", re.IGNORECASE), "for the time being"),
    (re.compile(r"\bfrom now on\b", re.IGNORECASE), "going forward"),
)

#: Idioms whose meaning turns on the story's own date ("unknown until now"):
#: no rewrite is safe, so the claim is dropped rather than stored wrong.
_AMBIGUOUS_TIME_IDIOMS = re.compile(
    r"\b(?:by|until|till|up to) now\b", re.IGNORECASE
)


def _soften_time_idioms(text: str) -> Optional[str]:
    """Replace "now" idioms with date-free wording; None when one is ambiguous."""
    if _AMBIGUOUS_TIME_IDIOMS.search(text):
        return None
    for pattern, replacement in _TIME_IDIOMS:
        text = pattern.sub(replacement, text)
    return re.sub(r"\s+([,.;:!?])", r"\1", re.sub(r"\s+", " ", text)).strip()


def absolutize_relative_time(value: object, published: object, *, kind: str | None = None) -> Optional[str]:
    """Rewrite relative-time words in ``value`` to grammatical absolute dates.

    Every rewrite keeps the date attached to a preposition, so a sentence never
    ends up with a bare calendar date: "begins today" becomes "begins on October
    7, 2026", "is out now on PS5 and PC" becomes "is available on PS5 and PC as
    of October 7, 2026", and "now" or "currently" become "as of <date>". When a
    phrase already follows a date preposition ("from today") the duplicate "on"
    is dropped. "yesterday" and "tomorrow" shift by a day.

    Idioms built on "now" ("now and then", "for now", "from now on") become
    date-free wording, and "by/until/up to now" drops the claim (``None``).

    "today", "now", "currently" are not replaced when they appear inside a
    claim of kind ``statement``, and not when they follow a form of "to be"
    ("is today", "are now"); those are removed instead. Event claims such as
    "Nvidia announced a new card today" keep anchoring.

    Returns the rewritten value, the unchanged value when it holds no
    relative-time word, or ``None`` when it does but ``published`` gives no date
    to convert from (the caller drops that claim rather than store a stale one).
    """
    text = str(value or "")
    words = _relative_time_words()
    if not text or not words:
        return text
    softened = _soften_time_idioms(text)
    if softened is None:
        return None
    text = softened
    pattern = re.compile(
        r"(?<!\w)(" + "|".join(re.escape(word) for word in words) + r")(?!\w)",
        re.IGNORECASE,
    )
    if not pattern.search(text):
        return text
    published_date = _as_date(published)
    if published_date is None:
        return None

    def _date(day: dt.date) -> str:
        return f"{_MONTH_NAMES[day.month]} {day.day}, {day.year}"

    had_out_now = False
    kind_token = str(kind or "").strip().lower()
    statement_kind = kind_token == "statement"
    protected = gates.protected_name_spans(text)

    def replace(match: re.Match) -> str:
        nonlocal had_out_now
        if any(start <= match.start() and match.end() <= end for start, end in protected):
            return match.group(0)  # part of a name such as "Now & Later Packs"
        word = match.group(0).lower()
        if word == "out now":
            had_out_now = True
            return "available"
        if word in ("today", "now", "currently"):
            prefix_text = text[: match.start()]
            # Check if preceded by a form of "to be"
            before = prefix_text.rstrip().lower()
            if re.search(r"\b(?:is|are|was|were|be|been|being)\s*$", before):
                return ""
            if statement_kind:
                return ""
        delta = {"yesterday": -1, "tomorrow": 1}.get(word, 0)
        day = published_date + dt.timedelta(days=delta)
        if word in ("now", "currently"):
            return f"as of {_date(day)}"
        prefix = "" if _follows_date_preposition(text, match) else "on "
        return prefix + _date(day)

    rewritten = pattern.sub(replace, text)
    rewritten = re.sub(r"\s+", " ", rewritten).strip()
    if had_out_now:
        rewritten = f"{rewritten} as of {_date(published_date)}".strip()
    return rewritten



def _has_relative_time(value: object) -> bool:
    """True when a value contains a configured relative-time word."""
    text = gates.strip_protected_names(value)
    words = _relative_time_words()
    if not text or not words:
        return False
    pattern = re.compile(
        r"(?<!\w)(" + "|".join(re.escape(word) for word in words) + r")(?!\w)",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


def _anchor_info(source: dict) -> dict:
    """Resolve a source's two publication anchors and which one to use.

    ``url``/``feed`` are the anchors as dates, ``feed_raw`` the feed string as
    stored (for the sheet), ``used`` the anchor to absolutize from (the URL date
    when present, else the feed date), and ``ambiguous`` true when the two dates
    differ by more than a day -- too far apart to trust either.
    """
    url = _source_url_date(source)
    feed = _source_feed_date(source)
    info: dict = {
        "url": url, "feed": feed, "feed_raw": source.get("published"),
        "used": None, "gap_days": None, "ambiguous": False,
    }
    if url is not None and feed is not None:
        info["gap_days"] = abs((url - feed).days)
        if info["gap_days"] <= 1:
            info["used"] = "url"
        else:
            info["ambiguous"] = True
    elif url is not None:
        info["used"] = "url"
    elif feed is not None:
        info["used"] = "feed"
    return info


def _anchor_strings(info: dict) -> dict:
    """The two anchors as stored (ISO date / raw feed string or ``None``)."""
    return {
        "url": info["url"].isoformat() if info["url"] is not None else None,
        "feed": info["feed_raw"] if info["feed"] is not None else None,
    }


def _anchor_note(link: str, info: dict) -> Optional[dict]:
    """A sheet note about a source's anchors, or ``None`` when none is needed.

    Anchors that agree need no note; a single anchor is recorded (which one was
    used) and so is a one-day disagreement (the URL date is used). The note never
    touches the claim text.
    """
    url, feed = info["url"], info["feed"]
    if url is not None and feed is not None and url == feed:
        return None
    if not info["ambiguous"] and info["used"] is None:
        return None
    note = {
        "source": link,
        "anchors": _anchor_strings(info),
        "used": info["used"],
        "differs": bool(url is not None and feed is not None and url != feed),
        "gap_days": info["gap_days"],
    }
    if info["ambiguous"]:
        note["reason"] = "ambiguous publication date"
    return note


def _absolutize_claims(
    claims: list[dict],
    sources: list[dict],
    *,
    story_id: str = "",
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Replace relative-time values with dates using each source's anchor.

    Returns ``(kept, dropped, anchor_notes, ambiguous_details)``. ``dropped`` are
    claims whose value holds a relative-time word but which have no date to
    convert from. When the URL date and the feed date disagree by more than a day
    the source's anchors are too far apart to trust, so every claim of that source
    whose value holds a relative-time word is dropped as ``ambiguous_details``
    (with both anchors, for the sheet's grounding block) instead of being dated
    from either; the source's other claims are kept unchanged. ``anchor_notes``
    records which anchor was used for each source (and any disagreement).
    """
    by_url = _sources_by_url(sources)
    kept: list[dict] = []
    dropped: list[dict] = []
    notes: list[dict] = []
    ambiguous_details: list[dict] = []
    noted: set[str] = set()
    for claim in claims:
        source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
        link = str(source.get("link") or claim.get("source_url") or "")
        info = _anchor_info(source)
        if link not in noted:
            note = _anchor_note(link, info)
            if note is not None:
                notes.append(note)
            noted.add(link)
        if info["ambiguous"]:
            if _has_relative_time(claim.get("value")):
                ambiguous_details.append(
                    {
                        "claim": claim,
                        "reason": "ambiguous publication date",
                        "anchors": _anchor_strings(info),
                    }
                )
                logger.warning(
                    "story %s: dropping claim with a relative time and an ambiguous "
                    "publication date (url %s vs feed %s): %r",
                    story_id or "?",
                    _anchor_strings(info)["url"],
                    _anchor_strings(info)["feed"],
                    claim.get("value"),
                )
            else:
                kept.append(claim)
            continue
        anchor = info["url"] if info["used"] == "url" else info["feed"]
        rewritten = absolutize_relative_time(claim.get("value"), anchor, kind=claim.get("kind"))
        if rewritten is None:
            dropped.append(claim)
            logger.warning(
                "story %s: dropping claim with a relative time and no date: %r",
                story_id or "?",
                claim.get("value"),
            )
            continue
        kept.append({**claim, "value": rewritten})
    return kept, dropped, notes, ambiguous_details



# --- grounding: a claim's value must stay inside its own source ---------------

_GROUNDING_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_GROUNDING_WORD_RE = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")

#: Absolute qualifiers that only a source may state. A value that adds one on
#: its own ("full", "complete") claims more than the article does.
_ABSOLUTE_QUALIFIERS = (
    "full", "complete", "entire", "all", "every", "only",
    "first-ever", "official", "officially", "out now", "currently",
)

#: Contrast connectives that must be stated by the source before a claim label
#: may use them ("... and not a day-one fighter").
_CONTRAST_MARKERS = ("and not", "but not", "rather than", "instead of")


def _numbers_in(text: object) -> set[str]:
    """Digit figures in ``text`` with thousands separators removed."""
    return {
        match.replace(",", "").rstrip(".")
        for match in _GROUNDING_NUMBER_RE.findall(str(text or ""))
    }


def _capitalized_terms(text: object) -> set[str]:
    """Normalized capitalized terms in a value, ignoring its first (sentence) word.

    Sentence-initial capitalization is not evidence, so "The" is skipped while
    real names and acronyms ("PvE", "Steam", "October") are checked against the
    source text. Each term is normalized (:func:`_grounding_normalize`), so a
    possessive or curly apostrophe never hides a name the source states bare
    ("Dawnwalker's" matches "Dawnwalker" and "Dawnwalker’s"; "Michał" matches
    "Michal").
    """
    raw = str(text or "")
    tokens = _GROUNDING_WORD_RE.findall(raw)
    terms: set[str] = set()
    for index, token in enumerate(tokens):
        if index == 0:
            continue
        if token[0].isupper() and any(char.isalpha() for char in token):
            term = _grounding_normalize(token)
            if term:
                terms.add(term)
    return terms


def _word_in(text: object, phrase: str) -> bool:
    """True when ``phrase`` appears in ``text`` on word boundaries, folded."""
    haystack = cluster.strip_diacritics(text).lower()
    needle = cluster.strip_diacritics(phrase).lower()
    if not needle:
        return False
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", haystack) is not None


def _grounding_normalize(text: object) -> str:
    """Case-, diacritics-, apostrophe- and possessive-insensitive form.

    ``cluster.match_normalize`` folds case and diacritics (its explicit map
    covers the letters NFKD never decomposes: ł, ø, đ, ß, æ, œ), treats curly
    and straight apostrophes alike and strips possessive "'s"/"s'". Applying it
    to both sides of every capitalized-term match means a claim's
    "Dawnwalker's" is grounded by a source that writes "Dawnwalker" or
    "Dawnwalker’s".
    """
    return cluster.match_normalize(str(text or ""))


def _grounding_term_in(haystack: str, term: str) -> bool:
    """True when a normalized term sits on word boundaries in a haystack.

    Both arguments come from :func:`_grounding_normalize`, so spaces are the
    only word separators and spaced containment is exact boundary matching.
    """
    if not term:
        return False
    return f" {term} " in f" {haystack} "


#: Month name (full or abbreviated) -> calendar month number, for parsing
#: dates written as words.
_MONTH_NUMBERS = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_MONTH_WORD = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
    r"jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|"
    r"dec(?:ember)?)"
)
_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")
_MONTH_FIRST_DATE_RE = re.compile(
    rf"\b(?P<month>{_MONTH_WORD})\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?"
    rf"(?:\s*,?\s*(?P<year>\d{{4}}))?(?!\d)",
    re.IGNORECASE,
)
_DAY_FIRST_DATE_RE = re.compile(
    rf"\b(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<month>{_MONTH_WORD})\.?"
    rf"(?:\s*,?\s*(?P<year>\d{{4}}))?(?!\d)",
    re.IGNORECASE,
)

#: A calendar date normalized to ``(year or None, month, day)``.
DateTuple = tuple[Optional[int], int, int]


def _date_matches(text: object) -> list[tuple[DateTuple, set[str]]]:
    """Every date in ``text`` as ``((year|None, month, day), digits-used)``."""
    raw = str(text or "")
    found: list[tuple[DateTuple, set[str]]] = []
    for match in _ISO_DATE_RE.finditer(raw):
        year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if 1 <= month <= 12 and 1 <= day <= 31:
            found.append(((year, month, day), {match.group(1), match.group(2), match.group(3)}))
    for pattern in (_MONTH_FIRST_DATE_RE, _DAY_FIRST_DATE_RE):
        for match in pattern.finditer(raw):
            month = _MONTH_NUMBERS.get(match.group("month").lower())
            if month is None:
                continue
            day = int(match.group("day"))
            if not 1 <= day <= 31:
                continue
            year = int(match.group("year")) if match.group("year") else None
            digits = {match.group("day")}
            if match.group("year"):
                digits.add(match.group("year"))
            found.append(((year, month, day), digits))
    return found


def _dates_in(text: object) -> set[DateTuple]:
    """Calendar dates in ``text``, in ISO, "November 2" or "2nd November" form."""
    return {date for date, _digits in _date_matches(text)}


def _date_number_tokens(text: object) -> set[str]:
    """Digit tokens that make up a date in ``text`` (so they are not read as figures)."""
    tokens: set[str] = set()
    for _date, digits in _date_matches(text):
        tokens |= digits
    return tokens


def _format_date(date: DateTuple) -> str:
    """Render a normalized date the way the pipeline writes dates."""
    year, month, day = date
    text = f"{_MONTH_NAMES[month]} {day}"
    return f"{text}, {year}" if year is not None else text


def _date_grounded(
    date: DateTuple,
    source_dates: set[DateTuple],
    anchors: Optional[Iterable[dt.date]],
) -> bool:
    """True when a value's date appears in the source or either anchor date.

    A date matches on month and day; a year given in the value must match too,
    but a source or anchor without a year still grounds the month and day
    ("2026-11-02" is grounded by a body that says only "November 2"). Both
    publication anchors count, so a date taken from either the URL date or the
    feed date is grounded.
    """
    year, month, day = date
    for source_year, source_month, source_day in source_dates:
        if source_month == month and source_day == day:
            if year is None or source_year is None or source_year == year:
                return True
    for anchor in anchors or ():
        if anchor.month == month and anchor.day == day:
            if year is None or anchor.year == year:
                return True
    return False


def _value_month_words(dates: set[DateTuple]) -> set[str]:
    """Month words (full and abbreviated) used by a value's dates, folded."""
    words: set[str] = set()
    for _year, month, _day in dates:
        name = _MONTH_NAMES[month].lower()
        words.add(name)
        words.add(name[:3])
    return words


def _anchor_tokens(anchor: Optional[dt.date]) -> tuple[set[str], set[str]]:
    """The figures and month names an anchor publication date grounds.

    A claim may state the feed item's own publication date even when the body
    only gives it relatively ("out now", "today"): every component of
    ``anchor`` -- year, month and day, in any common format, the month's name
    and abbreviation included -- counts as grounded, because those tokens come
    from the feed/URL date rather than the article text.
    """
    if anchor is None:
        return set(), set()
    figures = {
        str(anchor.year),
        f"{anchor.year:02d}"[-2:],
        str(anchor.month),
        f"{anchor.month:02d}",
        str(anchor.day),
        f"{anchor.day:02d}",
    }
    terms: set[str] = set()
    if 1 <= anchor.month <= 12:
        name = _MONTH_NAMES[anchor.month].lower()
        terms.add(name)
        terms.add(name[:3])
    return figures, terms


def grounding_failure(
    claim: dict,
    source_text: object,
    *,
    title: str = "",
    anchor: Optional[dt.date] = None,
    anchors: Optional[Iterable[dt.date]] = None,
) -> Optional[str]:
    """Why a claim's value or label goes beyond its source, or ``None``.

    Checked against the claim's own source text and title: every number in the
    value must appear in the text, every capitalized name or acronym the value
    uses must appear in the text or title, an absolute qualifier ("full",
    "complete") is allowed only when the text uses it, and a contrast connective
    in the label ("and not", "rather than") is allowed only when the text states
    it. Capitalized terms are matched after both sides share one normalization
    (:func:`_grounding_normalize`), so possessives, curly apostrophes and
    non-NFKD letters (ł, ø, đ, ß, æ, œ) never hide a name the source states in
    another spelling. ``anchors`` are the source's publication dates (its URL
    date and its feed date); a single ``anchor`` is accepted for callers that
    have only one. Figures equal to any component of an anchor (year, month,
    day, in any common format, the month's name and abbreviation included) count
    as grounded too, because such tokens come from the date rather than the body.

    Dates are compared as calendar dates, not digit strings, so a value written
    as "2026-11-02" is grounded by a body that says "November 2", and a value's
    date is grounded when it matches the source's month and day or either anchor
    date. The digits a date is made of are not treated as loose figures.
    """
    if anchors is None:
        anchors = [anchor] if anchor is not None else []
    else:
        anchors = list(anchors)
        if anchor is not None and anchor not in anchors:
            anchors.append(anchor)
    value = str(claim.get("value") or "")
    label = str(claim.get("claim") or "")
    source = str(source_text or "")
    haystack = _grounding_normalize(f"{source} {title}")
    anchor_figures: set[str] = set()
    anchor_terms: set[str] = set()
    for item in anchors:
        figures, terms = _anchor_tokens(item)
        anchor_figures |= figures
        anchor_terms |= terms
    value_dates = _dates_in(value)
    date_tokens = _date_number_tokens(value)
    missing_numbers = (
        _numbers_in(value) - _numbers_in(source) - anchor_figures - date_tokens
    )
    if missing_numbers:
        return f"value states {sorted(missing_numbers)} the source never gives"
    source_dates = _dates_in(source)
    month_words = _value_month_words(value_dates)
    for date in sorted(value_dates, key=lambda item: -1 if item[0] is None else item[0]):
        if not _date_grounded(date, source_dates, anchors):
            return f"value states the date {_format_date(date)} the source never gives"
    for term in _capitalized_terms(value):
        if term in anchor_terms or term in month_words:
            continue
        if not _grounding_term_in(haystack, term):
            return f"value names {term!r} the source never gives"
    for qualifier in _ABSOLUTE_QUALIFIERS:
        if _word_in(value, qualifier) and not _word_in(source, qualifier):
            return f"value uses {qualifier!r} the source never states"
    for marker in _CONTRAST_MARKERS:
        if _word_in(label, marker) and not _word_in(source, marker):
            return f"label adds the contrast {marker!r} the source never states"
    return None


def ground_claims_details(
    claims: list[dict],
    sources: list[dict],
    *,
    story_id: str = "",
) -> tuple[list[dict], list[dict]]:
    """Drop unsupported claims, returning ``(kept, dropped_details)``.

    Each entry in ``dropped_details`` is ``{"claim": <claim>, "reason": <str>}``
    so the caller can persist why a claim was discarded. Each claim is checked
    against its own source's text; the source's publication anchors (its URL date
    and its feed date) are passed, so either date's tokens count as grounded and a
    feed-only or URL-only date is never treated as ungrounded.
    """
    by_url = _sources_by_url(sources)
    kept: list[dict] = []
    dropped: list[dict] = []
    for claim in claims:
        source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
        reason = grounding_failure(
            claim,
            source.get("text") or "",
            title=str(source.get("title") or ""),
            anchors=_source_anchors(source),
        )
        if reason is None:
            kept.append(claim)
        else:
            dropped.append({"claim": claim, "reason": reason})
            logger.warning(
                "story %s: dropping ungrounded claim from %s (%s): %r",
                story_id or "?",
                claim.get("source_url"),
                reason,
                claim.get("claim"),
            )
    return kept, dropped


def ground_claims(
    claims: list[dict],
    sources: list[dict],
    *,
    story_id: str = "",
) -> tuple[list[dict], list[dict]]:
    """Drop claims whose value or label is not supported by their own source."""
    kept, dropped_details = ground_claims_details(claims, sources, story_id=story_id)
    return kept, [entry["claim"] for entry in dropped_details]


# --- bylines: a company post's speaker is the person it names -----------------

#: A company's own post opens with its author. Three explicit forms are
#: trusted: a self-introduction ("I'm <Name>, <role> at <Company>"), a byline
#: ("by <Name>, <Role>, <Company>") and a byline line ("<Name>, <Role>,
#: <Company>"). Ordinary prose that merely mentions a name is never a byline.
_BYLINE_NAME = r"[^\W_][\w'’-]*(?:\s+[^\W_][\w'’-]*){0,3}?"
_BYLINE_ORG = r"[^\W_][\w'’&\-]*(?:\s+[^\W_][\w'’&\-]*){0,4}"
_BYLINE_RE = re.compile(
    r"\bI(?:['’]m| am)\s+"
    rf"({_BYLINE_NAME})\s*,\s*[^.\n]{{0,80}}?\b(?:at|of|for)\s+({_BYLINE_ORG})",
    re.IGNORECASE,
)
#: "by <Name>, <Role>, <Company>" — a byline line where the role is optional.
_BYLINE_BY_RE = re.compile(
    rf"\bby\s+({_BYLINE_NAME})\s*,\s*([^,.\n]{{0,60}}?),\s*({_BYLINE_ORG})",
    re.IGNORECASE,
)
#: "<Name>, <Role>, <Company>" opening a company post.
_BYLINE_ROLE_RE = re.compile(
    rf"^\s*({_BYLINE_NAME})\s*,\s*([^,.\n]{{0,60}}?),\s*({_BYLINE_ORG})",
    re.IGNORECASE,
)


def _extract_byline(text: object) -> tuple[str, str]:
    """The ``(name, organization)`` a post's byline states, or ``("", "")``."""
    raw = str(text or "")
    for match in _BYLINE_RE.finditer(raw):
        return match.group(1).strip(), match.group(2).strip()
    byline = _BYLINE_BY_RE.search(raw)
    if byline:
        return byline.group(1).strip(), byline.group(3).strip()
    role_line = _BYLINE_ROLE_RE.search(raw)
    if role_line:
        return role_line.group(1).strip(), role_line.group(3).strip()
    return "", ""


def _is_own_site(source: dict) -> bool:
    """True when the gathered source is a tier-1 organization's own site."""
    try:
        return int(source.get("tier") or 0) == 1
    except (TypeError, ValueError):
        return False


def _self_attribution(
    text: str, source: dict, byline_name: str, byline_org: str, aliases: dict[str, str]
) -> str:
    """The origin a company's own first-person post attributes to itself, or "".

    Only a tier-1 own-site post that carries a byline self-attributes. The
    organization the byline states wins ("Producer, Arc System Works"); else the
    named person; else the source's owner. An outlet article using "we" or "I"
    never reaches here, so its unattributed claims stay unstated.
    """
    if not _is_own_site(source) or not (byline_name or byline_org):
        return ""
    if byline_org:
        return canonicalize_origin(byline_org, aliases)
    if byline_name and _origin_in_text(byline_name, text, aliases):
        return canonicalize_origin(byline_name, aliases)
    owner = source.get("owner")
    if owner:
        return canonicalize_origin(owner, aliases)
    return ""


def _is_publication(name: object, source: dict) -> bool:
    """True when ``name`` is the publishing outlet itself, not a speaker's org.

    A publication ("PlayStation Blog") is not the organization a bylined person
    speaks for, so it must be replaced by the byline's own organization.
    """
    key = _origin_key(name)
    if not key:
        return False
    for field in ("source_name", "owner"):
        target = _origin_key(source.get(field))
        if target and (key == target or _contains_name(key, target)):
            return True
    return False


# --- origin canonicalization and verification --------------------------------


def _strip_possessive(text: str) -> str:
    return re.sub(r"['\u2019]s\b", "", text)


def _origin_key(origin: object) -> str:
    """Match key for an origin: punctuation-free, lowercased, titles stripped.

    Used for alias lookup, source-text verification and containment, so casing,
    possessives, leading titles and punctuation never split one origin into
    several spellings of the same name.
    """
    words = cluster.normalize_title(_strip_possessive(str(origin or "").lower())).split()
    while words and (words[0] in _ORIGIN_TITLE_WORDS or words[0] in _ORIGIN_LEADING_JOINERS):
        words.pop(0)
    return " ".join(words)


def _origin_display(origin: object) -> str:
    """Canonical human-readable origin: lowercased, no possessive, no leading title."""
    text = re.sub(r"\s+", " ", _strip_possessive(str(origin or "").lower())).strip()
    text = text.strip(" \t.,;:!?")
    words = text.split()
    while words and (words[0] in _ORIGIN_TITLE_WORDS or words[0] in _ORIGIN_LEADING_JOINERS):
        words.pop(0)
    return " ".join(words)


def _contains_name(haystack: str, needle: str) -> bool:
    """True when match-normalized ``needle`` appears in ``haystack`` on word boundaries."""
    if not needle:
        return False
    return re.search(rf"\b{re.escape(needle)}\b", haystack) is not None


# --- source-name validity and coreference ------------------------------------


def _origin_alias_pairs(aliases: dict[str, str]) -> list[tuple[str, str]]:
    """``(match key, canonical name)`` pairs from an alias map.

    Both the alias keys and the canonical values contribute, so a phrase either
    spelled like an alias or like the canonical name resolves.
    """
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for alias, canonical in aliases.items():
        key = _origin_key(alias)
        pair = (key, canonical)
        if key and pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    for canonical in set(aliases.values()):
        key = _origin_key(canonical)
        pair = (key, canonical)
        if key and pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    return pairs


def _is_coreference_phrase(value: object) -> bool:
    """True for a definite/possessive back-reference ("the company", "its studio").

    The coreference noun may close a longer capture: a document noun wrapped
    around the role ("an update the developer") or a conjunction before it
    ("even though the studio") still stands for the organization, so any
    trailing run of words that is itself a coreference phrase qualifies.
    """
    words = _origin_key(value).split()
    while words:
        while words and words[0] in _COREFERENCE_LEADERS:
            words.pop(0)
        if not words:
            return False
        if " ".join(words) in _COREFERENCE_NOUNS:
            return True
        words.pop(0)
    return False


def _is_document_or_product(key: str) -> bool:
    """True when a match key names a document or product, never a source."""
    if not key:
        return True
    if key in _DOCUMENT_NOUNS or key in _NON_SOURCE_TERMS or key in _NON_SOURCE_PHRASES:
        return True
    words = key.split()
    return bool(words) and words[-1] in _NON_SOURCE_TERMS


def _is_filler_capture(key: str) -> bool:
    """True when every token of a capture is a stop word or an anonymous token."""
    tokens = _anonymous_tokens(key)
    if not tokens:
        return True
    vocabulary = _STOP_WORDS | anonymous_vocabulary() | _FILLER_WORDS
    return all(token in vocabulary for token in tokens)


def _is_valid_source_name(
    raw: object,
    resolved: object,
    aliases: dict[str, str],
    entities: list[str] | None = None,
) -> bool:
    """True when a cue capture may name a source at all.

    A source is a proper-noun phrase that is neither a document ("blog post",
    "statement"), a product or piece of software ("Launcher", "Wine", "Steam
    Deck") nor an all-filler capture ("four industry sources", "the"). A name in
    an alias map always counts.
    """
    key = _origin_key(resolved) or _origin_key(raw)
    if not key:
        return False
    if _is_known_origin_name(key, aliases):
        return True
    if _is_coreference_phrase(key):
        return True
    if _is_document_or_product(key):
        return False
    if _is_filler_capture(key):
        return False
    if _is_product_origin(resolved if resolved is not None else raw, entities):
        return False
    return True


def _strip_leading_roles(raw: object) -> str:
    """Drop a leading lowercase role phrase ("senior editor Alice") from a capture."""
    words = re.findall(r"[A-Za-z][\w'’\-]*", str(raw or ""))
    while len(words) > 1 and words[0][:1].islower():
        words.pop(0)
    return " ".join(words)


def _resolve_cue_source(
    raw: object,
    text: str = "",
    position: int = 0,
    aliases: dict[str, str] | None = None,
    entities: list[str] | None = None,
    *,
    title: str = "",
    outlet: str = "",
) -> str:
    """Resolve one cue capture to a canonical source name, or "".

    An alias anywhere in the capture wins ("Epic blog post" -> "Epic Games"). A
    coreference phrase ("the company") resolves to the nearest organization named
    before it in its resolution window (:func:`_nearest_preceding_organization`),
    or "" when that window names none -- or names more than one.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    key = _origin_key(raw)
    if not key:
        return ""
    if _is_coreference_phrase(key):
        return _nearest_preceding_organization(
            text, position, aliases, entities=entities, title=title, outlet=outlet
        )
    best = ""
    best_len = -1
    for name, canonical in _origin_alias_pairs(aliases):
        if len(name) > best_len and _contains_name(key, name):
            best, best_len = canonical, len(name)
    if best:
        return best
    remainder = _strip_leading_roles(raw)
    rkey = _origin_key(remainder)
    if rkey and rkey != key:
        best = ""
        best_len = -1
        for name, canonical in _origin_alias_pairs(aliases):
            if len(name) > best_len and _contains_name(rkey, name):
                best, best_len = canonical, len(name)
        if best:
            return best
    return _origin_display(remainder or raw)


def _is_organization_name(value: object, organizations: frozenset[str]) -> bool:
    """True when ``value`` is a known organization or has a corporate suffix."""
    return _matches_organization(value, organizations) or _has_corporate_suffix(value)


#: How many sentences before a cue may still name the organization a role
#: phrase stands for, even across a paragraph boundary.
_ROLE_PHRASE_MAX_SENTENCES_BEFORE = 8


def _trim_organization_chunk(
    raw: str,
    organizations: frozenset[str],
    aliases: dict[str, str],
) -> str:
    """The shortest leading run of ``raw`` that names the organization.

    A capitalized chunk can swallow the sentence around it ("Techland
    announced the delay"); the organization is its shortest exact name -- an
    allowlist key, an alias key or a corporate-suffix form -- with a
    containment-only match as the fallback for names the maps do not list.
    """
    words = raw.split()
    alias_keys = {name for name, _ in _origin_alias_pairs(aliases)}
    for end in range(1, len(words) + 1):
        prefix = " ".join(words[:end])
        key = _origin_key(prefix)
        if key and (key in organizations or key in alias_keys or _has_corporate_suffix(prefix)):
            return prefix
    for end in range(1, len(words) + 1):
        prefix = " ".join(words[:end])
        if _matches_organization(prefix, organizations) or any(
            _contains_name(_origin_key(prefix), name) for name in alias_keys
        ):
            return prefix
    return raw


def _organization_candidates_before(
    segments: list[str],
    *,
    aliases: dict[str, str],
    entities: list[str] | None = None,
    outlet: str = "",
) -> list[str]:
    """Organization names named in ``segments``, trimmed, in order, deduplicated.

    A candidate must look like an organization (allowlist, corporate suffix or
    alias map) and must not be a product, game or platform of the story, nor
    the publishing outlet itself ("Xbox Wire" never vouches for its own
    article's role phrase). Both the raw chunk and its trimmed name are
    guarded, so a product or outlet that only shows inside a longer chunk is
    still excluded.
    """
    organizations = load_organizations()
    products = _product_entity_names()
    seen: set[str] = set()
    out: list[str] = []
    for segment in segments:
        for match in re.finditer(_CAP_NAME_CHUNK, segment):
            raw = match.group(0)
            key = _origin_key(raw)
            if not key:
                continue
            if not (_matches_organization(raw, organizations) or _has_corporate_suffix(raw)):
                if not any(
                    _contains_name(key, name) for name, _ in _origin_alias_pairs(aliases)
                ):
                    continue
            if _is_product_origin(raw, entities) or _grounding_normalize(raw) in products:
                continue
            if outlet and _is_publication(raw, {"source_name": outlet}):
                continue
            name = _trim_organization_chunk(raw, organizations, aliases)
            name_key = _origin_key(name)
            if not name_key or name_key in seen:
                continue
            if _is_product_origin(name, entities) or _grounding_normalize(name) in products:
                continue
            if outlet and _is_publication(name, {"source_name": outlet}):
                continue
            seen.add(name_key)
            out.append(name)
    return out


def _nearest_preceding_organization(
    text: str,
    position: int,
    aliases: dict[str, str] | None = None,
    *,
    entities: list[str] | None = None,
    title: str = "",
    outlet: str = "",
) -> str:
    """The organization a role phrase at ``position`` stands for, or "".

    The window is the cue's own sentence up to the phrase plus every earlier
    sentence that shares its paragraph or sits within
    :data:`_ROLE_PHRASE_MAX_SENTENCES_BEFORE` sentences of it. Candidates that
    are products or the publishing outlet are dropped, and the phrase resolves
    only when exactly one organization remains -- unless the headline names
    exactly one of them, which then wins. Several candidates the headline
    cannot break never guess: the phrase stays unresolved.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    text = str(text or "")
    position = max(0, int(position))
    sentences = _sentences_with_positions(text)
    starts = _sentence_starts(text)
    cue_index = -1
    cue_pi = -1
    for index, (pi, _si, _sent) in enumerate(sentences):
        if starts.get((pi, _si), 0) <= position:
            cue_index, cue_pi = index, pi
    segments: list[str] = []
    if cue_index >= 0:
        _pi, _si, sent = sentences[cue_index]
        prefix = text[starts.get((_pi, _si), 0) : position]
        if prefix.strip():
            segments.append(prefix)
    elif text[:position].strip():
        segments.append(text[:position])
    if cue_index > 0:
        earlier = [
            sentences[index][2]
            for index in range(cue_index)
            if sentences[index][0] == cue_pi
            or cue_index - index <= _ROLE_PHRASE_MAX_SENTENCES_BEFORE
        ]
        segments = earlier + segments
    candidates = _organization_candidates_before(
        segments, aliases=aliases, entities=entities, outlet=outlet
    )
    if not candidates:
        return ""
    folded_title = _grounding_normalize(title)
    pool = candidates
    if len(pool) > 1 and folded_title:
        named = [
            raw
            for raw in pool
            if _grounding_term_in(folded_title, _origin_key(raw))
        ]
        if len(named) == 1:
            pool = named
    if len(pool) != 1:
        return ""
    resolved = _resolve_cue_source(pool[0], text, 0, aliases)
    return resolved or _origin_display(pool[0])


def load_origin_aliases(path: str | Path | None = None) -> dict[str, str]:
    """Alias -> canonical origin map from ``data/origins.json``.

    Optional: a missing, unreadable or malformed file yields ``{}`` so
    extraction still runs. Alias keys are stored under their match key
    (:func:`_origin_key`) and values under their canonical display name, so
    lookups ignore case, possessives, titles and punctuation.
    """
    path = Path(path) if path else DEFAULT_ORIGIN_ALIASES_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    raw = data.get("aliases") if isinstance(data, dict) else None
    if not isinstance(raw, dict):
        return {}
    aliases: dict[str, str] = {}
    for alias, canonical in raw.items():
        if not isinstance(canonical, str):
            continue
        key = _origin_key(alias)
        name = _origin_display(canonical)
        if key and name:
            aliases[key] = name
    # Organization short forms ("Epic") resolve to the canonical name declared in
    # data/orgs.json ("Epic Games"), so the sheet, the confirmation block and the
    # writer never see the short form. Explicit origins.json aliases win.
    for key, name in load_organization_aliases().items():
        aliases.setdefault(key, name)
    return aliases


def load_organization_aliases(path: str | Path | None = None) -> dict[str, str]:
    """Alias -> canonical organization name map from ``data/orgs.json``.

    Only entries that declare both a canonical name and aliases contribute;
    a plain string entry has no short form. Alias keys and values follow the
    same :func:`_origin_key` / :func:`_origin_display` normalization as
    :func:`load_origin_aliases`, so casing, possessives and punctuation never
    matter. A missing or malformed file yields ``{}``.
    """
    path = Path(path) if path else DEFAULT_ORGS_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    raw = data.get("organizations") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return {}
    aliases: dict[str, str] = {}
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        canonical = entry.get("canonical")
        if not isinstance(canonical, str):
            continue
        name = _origin_display(canonical)
        if not name:
            continue
        for alias in entry.get("aliases") or []:
            key = _origin_key(alias)
            if key:
                aliases[key] = name
    return aliases


_ORGANIZATIONS_CACHE: tuple[tuple[int, int] | None, frozenset[str]] | None = None


def load_organizations(path: str | Path | None = None) -> frozenset[str]:
    """Known organization match keys from ``data/orgs.json``.

    The file is ``{"organizations": [...]}`` where each entry is either a name
    string or ``{"canonical": ..., "aliases": [...]}``. Keys are stored under
    :func:`_origin_key`, so casing, possessives and punctuation never matter.
    Cached by file mtime/size; a missing or malformed file yields an empty set
    so extraction still runs.
    """
    global _ORGANIZATIONS_CACHE
    path = Path(path) if path else DEFAULT_ORGS_PATH
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        _ORGANIZATIONS_CACHE = (None, frozenset())
        return frozenset()
    if _ORGANIZATIONS_CACHE is not None and _ORGANIZATIONS_CACHE[0] == stamp:
        return _ORGANIZATIONS_CACHE[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _ORGANIZATIONS_CACHE = (stamp, frozenset())
        return frozenset()
    raw = data.get("organizations") if isinstance(data, dict) else data
    keys: set[str] = set()
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                key = _origin_key(entry)
                if key:
                    keys.add(key)
            elif isinstance(entry, dict):
                for name in [entry.get("canonical"), *(entry.get("aliases") or [])]:
                    key = _origin_key(name)
                    if key:
                        keys.add(key)
    frozen = frozenset(keys)
    _ORGANIZATIONS_CACHE = (stamp, frozen)
    return frozen


def canonicalize_origin(origin: object, aliases: dict[str, str] | None = None) -> str:
    """Resolve one origin string to its canonical name.

    An alias in :func:`load_origin_aliases` is mapped to its canonical name, and
    when a canonical name appears inside the origin ("Rhys Elliott of Alinea
    Analytics") the firm wins, so a person named alongside a firm counts as the
    firm. Empty or ``unstated`` input stays :data:`UNSTATED_ORIGIN`.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    key = _origin_key(origin)
    if not key or key == UNSTATED_ORIGIN:
        return UNSTATED_ORIGIN
    if key in aliases:
        return aliases[key]
    embedded = [
        canonical
        for canonical in set(aliases.values())
        if _contains_name(key, _origin_key(canonical))
    ]
    if embedded:
        return max(embedded, key=len)
    return _origin_display(origin) or UNSTATED_ORIGIN


def _origin_names(origin: object, aliases: dict[str, str]) -> set[str]:
    """Every match key that identifies an origin: its own form, its canonical
    name, and any alias that resolves to that canonical name."""
    canonical = canonicalize_origin(origin, aliases)
    if canonical == UNSTATED_ORIGIN:
        return set()
    canonical_key = _origin_key(canonical)
    names = {_origin_key(origin), canonical_key}
    names.update(
        alias for alias, target in aliases.items() if _origin_key(target) == canonical_key
    )
    return {name for name in names if name}


def _origin_in_text(origin: object, text: str, aliases: dict[str, str]) -> bool:
    """True when any spelling of ``origin`` appears in the source ``text``."""
    haystack = _origin_key(text)
    if not haystack:
        return False
    return any(_contains_name(haystack, name) for name in _origin_names(origin, aliases))


def _anonymous_tokens(folded: str) -> list[str]:
    """The word tokens of a normalized origin, possessive "s" already stripped."""
    return [token for token in re.split(r"[^a-z0-9]+", folded) if token]


def _is_known_origin_name(folded: str, aliases: dict[str, str]) -> bool:
    """True when ``folded`` matches a known origin name or alias in origins.json."""
    if not folded:
        return False
    if folded in aliases:
        return True
    return any(_origin_key(canonical) == folded for canonical in aliases.values())


#: Speech verbs: their subject is a person who said something, so that person
#: stays a speaker even when they are also a headline entity.
_ATTRIBUTION_SPEECH_VERBS = (
    "said", "says", "say", "told", "tells", "tell", "admitted", "admits",
    "blames", "blamed", "claims", "claimed", "wrote", "writes", "posted",
    "posts", "tweeted", "tweets", "stated", "states", "explains", "explained",
    "added", "adds", "noted", "notes", "warned", "warns",
)
#: Announcement and reporting verbs: their subject is an organization (a company
#: or studio) that put something out. They never make a game, character or
#: product a speaker, so a game that "reveals" a roster stays a subject.
_ATTRIBUTION_ANNOUNCEMENT_VERBS = (
    "announced", "announces", "revealed", "reveals", "confirmed", "confirms",
    "unveiled", "unveils", "detailed", "details", "shared", "shares",
    "reported", "reports", "estimated", "estimates", "suggested", "suggests",
    "alleged", "alleges",
)
_ATTRIBUTION_VERBS = tuple(
    dict.fromkeys(_ATTRIBUTION_SPEECH_VERBS + _ATTRIBUTION_ANNOUNCEMENT_VERBS)
)
_SPEECH_VERB_RE = "|".join(sorted(set(_ATTRIBUTION_SPEECH_VERBS), key=len, reverse=True))
_ATTRIBUTION_VERB_RE = "|".join(sorted(set(_ATTRIBUTION_VERBS), key=len, reverse=True))
_ATTRIBUTION_LEAD_RE = (
    r"in a statement from|in a statement|"
    r"according to|data from|figures from|numbers from|estimates from|per|citing"
)
#: A capitalized origin chunk (up to four words) after a lead cue or before a
#: verb. Capitalization is the cheap way to find a name without an NLP parser.
_NAME_CHUNK = r"[A-Za-z][\w'’&\-\']*(?:\s+(?!has\b|have\b|had\b|is\b|was\b|were\b|will\b)[A-Za-z][\w'’&\-\']*){0,3}"
#: The lead cue is matched case-insensitively (``(?i:...)``) but the origin and
#: its filler are not: the filler may only be lowercase (adverbs, articles), so
#: "according to an Epic blog post" captures "Epic blog post" rather than the
#: capitalized words eating into the name. "via" and "in an interview with" are
#: deliberately not leads: they place a product or an outlet next to the claim,
#: never a source of it.
_LEAD_CUE_RE = re.compile(
    rf"\b(?i:{_ATTRIBUTION_LEAD_RE})\s+(?:[a-z]+\s+){{0,4}}(?P<origin>{_NAME_CHUNK})"
)
_SUBJECT_CUE_RE = re.compile(
    rf"\b(?P<origin>{_NAME_CHUNK})(?:\s*,[^,.\n]{{0,40}},)?"
    rf"\s+(?:(?:has|have|had|is|was|were|will)\s+)?(?P<verb>{_ATTRIBUTION_VERB_RE})\b",
    re.I,
)
#: A capitalized name chunk (up to four words). Unlike :data:`_NAME_CHUNK` the
#: first word must be capitalized, for the inverted headline form where the
#: organization follows the verb ("..., confirms Epic Games").
_CAP_NAME_CHUNK = (
    r"[A-Z][\w'’&\-]*(?:\s+(?!has\b|have\b|had\b|is\b|was\b|were\b|will\b)"
    r"[A-Za-z][\w'’&\-]*){0,3}"
)
_ANNOUNCEMENT_VERB_RE = "|".join(
    sorted(set(_ATTRIBUTION_ANNOUNCEMENT_VERBS), key=len, reverse=True)
)
#: Inverted headline attribution: the organization follows an announcement verb
#: ("Fortnite is coming to Linux, confirms Epic Games"). Only announcement verbs
#: qualify, so "said Dan Houser" stays a speech cue handled by the speech path.
_POST_VERB_CUE_RE = re.compile(
    rf"(?:,\s*|\s+)(?i:(?P<verb>{_ANNOUNCEMENT_VERB_RE}))\s+(?P<origin>{_CAP_NAME_CHUNK})\b"
)


def _sentences(text: str) -> list[str]:
    """Split ``text`` into sentences on end punctuation kept simple."""
    return [part for part in re.split(r"(?<=[.!?])\s+", str(text or "")) if part.strip()]


def _sentences_with_positions(text: str) -> list[tuple[int, int, str]]:
    """Sentences tagged ``(paragraph_index, index_in_paragraph)``.

    Paragraphs are separated by a blank line; the attribution window is clamped
    to one paragraph so a cue in an unrelated section never vouches for a claim.
    """
    out: list[tuple[int, int, str]] = []
    for pi, para in enumerate(re.split(r"\n\s*\n", str(text or ""))):
        for si, sent in enumerate(_sentences(para)):
            out.append((pi, si, sent))
    return out


def _sentence_starts(text: str) -> dict[tuple[int, int], int]:
    """Absolute character offset of each sentence, keyed ``(paragraph, index)``."""
    starts: dict[tuple[int, int], int] = {}
    cursor = 0
    for pi, para in enumerate(re.split(r"\n\s*\n", str(text or ""))):
        offset = cursor
        for si, sent in enumerate(_sentences(para)):
            idx = text.find(sent, offset)
            if idx < 0:
                idx = offset
            starts[(pi, si)] = idx
            offset = idx + len(sent)
        cursor = offset
    return starts


def _claim_key_terms(claim: dict) -> set[str]:
    """Stemmed content words of a claim's text and value, for sentence matching."""
    return _topic_words(claim.get("claim")) | _topic_words(claim.get("value"))


def _claim_attribution_window(
    text: str, claim: dict
) -> tuple[list[tuple[int, int, str]], list[tuple[int, int]]]:
    """The claim's attribution window and its strongest claim-hit positions.

    A sentence is in the window when it shares a paragraph with a sentence that
    carries the claim's key terms and sits within three sentences of it. The
    anchor hits are the sentence(s) with the most key terms in common, so a
    passing mention ("GTA Online") never outweighs the sentence that actually
    states the claim ("GTA 6 ... PC ... 2027"). When the claim shares no content
    word with the text (a paraphrase) the whole text is searched, so a genuine
    paraphrase is never dropped for lack of a local match.
    """
    sents = _sentences_with_positions(text)
    terms = _claim_key_terms(claim)
    scored = [
        (pi, si, len(_topic_words(sent) & terms))
        for pi, si, sent in sents
        if terms and (_topic_words(sent) & terms)
    ]
    if not terms or not scored:
        return sents, []
    all_hits = [(pi, si) for pi, si, _ in scored]
    best = max(score for _, _, score in scored)
    anchors = [(pi, si) for pi, si, score in scored if score == best]
    window = [
        (pi, si, sent)
        for pi, si, sent in sents
        if any(pi == hpi and abs(si - hsi) <= 3 for hpi, hsi in all_hits)
    ]
    return window, anchors


def _make_occurrence(
    raw: object,
    kind: str,
    text: str,
    position: int,
    pi: int,
    si: int,
    aliases: dict[str, str],
    entities: list[str] | None = None,
    *,
    title: str = "",
    outlet: str = "",
) -> Optional[dict]:
    """Build one cue occurrence, resolving coreference and alias captures.

    A coreference phrase ("the company") resolves to the organization in its
    resolution window, or yields no occurrence when that window is ambiguous
    or empty. For a normal capture the occurrence keeps the raw text as its
    ``origin`` (so callers see the wording the text used) and records the
    resolved canonical name as ``resolved``.
    """
    key = _origin_key(raw)
    if not key:
        return None
    if _is_coreference_phrase(key):
        resolved = _nearest_preceding_organization(
            text, abs(int(position)), aliases,
            entities=entities, title=title, outlet=outlet,
        )
        if not resolved:
            return None
        return {"origin": resolved, "resolved": resolved, "kind": kind, "pi": pi, "si": si}
    raw_text = str(raw).strip()
    resolved = _resolve_cue_source(
        raw_text, text, abs(int(position)), aliases, entities,
        title=title, outlet=outlet,
    )
    return {
        "origin": raw_text,
        "resolved": resolved or raw_text,
        "kind": kind,
        "pi": pi,
        "si": si,
    }


def _leading_source(
    sent: str,
    base: int,
    text: str,
    aliases: dict[str, str],
    entities: list[str] | None,
    *,
    title: str = "",
    outlet: str = "",
) -> Optional[tuple[str, int, int]]:
    """The first plausible source named at the start of a sentence, or None.

    A clause subject ("Epic Games, which earlier said ...") is only trusted when
    it is at least a two-word name or a known organization, so a stray capitalized
    word ("Fortnite", "Staff", "Per") never becomes a source.
    """
    organizations = load_organizations()
    for match in re.finditer(_CAP_NAME_CHUNK, sent):
        raw = match.group(0)
        resolved = _resolve_cue_source(
            raw, text, base + match.start(), aliases, entities,
            title=title, outlet=outlet,
        )
        if not resolved:
            continue
        key = _origin_key(resolved)
        if not key or not _is_valid_source_name(raw, resolved, aliases, entities):
            continue
        if (
            len(key.split()) >= 2
            or _is_known_origin_name(key, aliases)
            or _is_organization_name(raw, organizations)
        ):
            return resolved, match.start(), match.end()
    return None


def _clause_subject_occurrences(
    sent: str,
    base: int,
    text: str,
    covered: list[tuple[int, int]],
    pi: int,
    si: int,
    aliases: dict[str, str],
    entities: list[str] | None,
    *,
    title: str = "",
    outlet: str = "",
) -> list[dict]:
    """Cue occurrences for a clause subject the subject regex missed.

    A headline such as "Epic Games vibe codes a new launcher, claims it starts
    46 percent faster" names its source once at the front and then attributes a
    later clause to it. For each attribution verb the subject regex did not
    already bind, when the sentence's leading source sits before the verb with
    a comma in between, the leading source owns that verb.
    """
    lead = _leading_source(sent, base, text, aliases, entities, title=title, outlet=outlet)
    if lead is None:
        return []
    resolved, _lstart, lend = lead
    out: list[dict] = []
    for match in re.finditer(rf"\b(?:{_ATTRIBUTION_VERB_RE})\b", sent, re.I):
        vstart, _vend = match.span()
        if any(cs <= vstart < ce for cs, ce in covered):
            continue
        if lend > vstart:
            continue
        between = sent[lend:vstart]
        if "," not in between or len(between) > 200:
            continue
        verb = match.group(0).lower()
        kind = "speech" if re.fullmatch(_SPEECH_VERB_RE, verb) else "announcement"
        out.append({"origin": resolved, "resolved": resolved, "kind": kind, "pi": pi, "si": si})
    return out


def _cue_occurrences(
    text: str,
    claim: dict,
    aliases: dict[str, str] | None = None,
    entities: list[str] | None = None,
    *,
    title: str = "",
    outlet: str = "",
) -> tuple[list[dict], list[tuple[int, int]]]:
    """Every attribution cue in the claim's window, with its verb kind.

    ``kind`` is ``"speech"`` (a person speaks), ``"announcement"`` (an
    organization puts something out) or ``"lead"`` (a reporting phrase such as
    "according to"). A cue that only names a document or product is dropped, and
    a coreference phrase is mapped to the organization it stands for.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    window, hits = _claim_attribution_window(text, claim)
    starts = _sentence_starts(text)
    occurrences: list[dict] = []
    for pi, si, sent in window:
        base = starts.get((pi, si), 0)
        covered: list[tuple[int, int]] = []
        for match in _LEAD_CUE_RE.finditer(sent):
            occ = _make_occurrence(
                match.group("origin").strip(), "lead", text,
                base + match.start("origin"), pi, si, aliases, entities,
                title=title, outlet=outlet,
            )
            if occ:
                occurrences.append(occ)
        for match in _SUBJECT_CUE_RE.finditer(sent):
            verb = match.group("verb").lower()
            kind = "speech" if re.fullmatch(_SPEECH_VERB_RE, verb) else "announcement"
            occ = _make_occurrence(
                match.group("origin").strip(), kind, text,
                base + match.start("origin"), pi, si, aliases, entities,
                title=title, outlet=outlet,
            )
            if occ:
                occurrences.append(occ)
            covered.append((match.start("verb"), match.end("verb")))
        occurrences.extend(
            _clause_subject_occurrences(
                sent, base, text, covered, pi, si, aliases, entities,
                title=title, outlet=outlet,
            )
        )
    return occurrences, hits


def _cue_distance(occurrence: dict, hits: list[tuple[int, int]]) -> tuple[int, int, int]:
    """Sort key for a cue: the nearest preceding cue to the claim wins.

    A cue in the claim's own sentence (distance 0) sorts first, then the closest
    sentence before it, then the closest sentence after it. Without a claim-hit
    sentence every cue ties, so the earliest in the text wins.
    """
    if not hits:
        return (0, 0, 0)
    best: tuple[int, int, int] | None = None
    for hpi, hsi in hits:
        if occurrence["pi"] != hpi:
            continue
        delta = occurrence["si"] - hsi
        key = (0, -delta, abs(delta)) if delta <= 0 else (1, delta, abs(delta))
        if best is None or key < best:
            best = key
    return best if best is not None else (2, 0, 0)


def _is_anonymous_origin(origin: object, aliases: dict[str, str]) -> bool:
    """True when a cue's origin names no real source ("sources", "unnamed sources").

    Closed-vocabulary rule: a phrase is anonymous only when every one of its
    tokens (lowercased, possessive "s" stripped) is in
    :func:`anonymous_vocabulary`. Any token outside the vocabulary makes it a
    name ("Insider Gaming", "Source Engine", "People Can Fly"), and a name in
    ``data/origins.json`` is always named.
    """
    folded = _origin_key(origin)
    if not folded:
        return True
    if _is_coreference_phrase(folded):
        return False
    if _is_known_origin_name(folded, aliases):
        return False
    tokens = _anonymous_tokens(folded)
    if not tokens:
        return True
    vocabulary = anonymous_vocabulary()
    return all(token in vocabulary for token in tokens)


def _attribution_winner(
    text: str,
    claim: dict,
    aliases: dict[str, str] | None = None,
    *,
    entities: list[str] | None = None,
    title: str = "",
    outlet: str = "",
) -> str:
    """The origin the nearest cue in the claim's window attributes it to, or "".

    "According to Bloomberg, A happened. Rockstar said B happened." attributes B
    to Rockstar: the later cue names a different source, so Bloomberg no longer
    carries forward, and with several cues the nearest preceding one wins.
    Anonymous cues ("according to sources") never outrank a named source, so a
    named outlet in the same sentence wins over a trailing "sources".
    """
    if aliases is None:
        aliases = load_origin_aliases()
    occurrences, hits = _cue_occurrences(
        text, claim, aliases, entities, title=title, outlet=outlet
    )
    best = ""
    best_key: tuple | None = None
    for index, occ in enumerate(occurrences):
        resolved = occ.get("resolved") or occ["origin"]
        if _is_anonymous_origin(resolved, aliases):
            continue
        if not _is_valid_source_name(occ["origin"], resolved, aliases):
            continue
        # A subject cue ("Epic Games claims ...") outranks a same-sentence lead
        # cue ("according to ..."), so the sentence's own subject owns its verb.
        kind_rank = 1 if occ["kind"] == "lead" else 0
        key = (_cue_distance(occ, hits), kind_rank, index)
        if best_key is None or key < best_key:
            best_key = key
            best = occ["origin"]
    return best


def _attribution_trace_entry(
    claim: dict,
    token: str,
    text: str,
    aliases: dict[str, str],
    *,
    entities: list[str] | None = None,
    title: str = "",
    outlet: str = "",
) -> dict:
    """A compact record of why a claim's origin could not be attributed.

    It lists the valid source names the claim's own window offered and the cue
    the winner rule settled on, so a downgrade can be diagnosed from the sheet
    without re-reading the article.
    """
    occurrences, _ = _cue_occurrences(
        text, claim, aliases, entities, title=title, outlet=outlet
    )
    cue_sources: list[str] = []
    for occurrence in occurrences:
        resolved = occurrence.get("resolved") or occurrence["origin"]
        if not _is_valid_source_name(occurrence["origin"], resolved, aliases):
            continue
        label = str(resolved) if str(resolved) == str(occurrence["origin"]) else (
            f"{occurrence['origin']} -> {resolved}"
        )
        if label not in cue_sources:
            cue_sources.append(label)
    return {
        "claim": str(claim.get("claim", ""))[:200],
        "origin": str(token),
        "cue_sources": cue_sources,
        "winner": _attribution_winner(
            text, claim, aliases, entities=entities, title=title, outlet=outlet
        ),
        "rule": "cue does not attribute the claim to this origin",
    }


def _speech_subjects(
    text: str,
    claim: dict,
    *,
    entities: list[str] | None = None,
    title: str = "",
    outlet: str = "",
) -> list[str]:
    """Origins that are the subject of a speech verb in the claim's window."""
    occurrences, _ = _cue_occurrences(
        text, claim, entities=entities, title=title, outlet=outlet
    )
    return [occurrence["origin"] for occurrence in occurrences if occurrence["kind"] == "speech"]


def _announcement_subjects(
    text: str,
    claim: dict,
    *,
    entities: list[str] | None = None,
    title: str = "",
    outlet: str = "",
) -> list[str]:
    """Origins that are the subject of an announcement verb in the claim's window.

    "Epic Games announced ...", "Nintendo confirmed ...": the subject puts the
    news out, which is what makes it an organization (and a first party).
    """
    occurrences, _ = _cue_occurrences(
        text, claim, entities=entities, title=title, outlet=outlet
    )
    return [
        occurrence["origin"] for occurrence in occurrences if occurrence["kind"] == "announcement"
    ]


def _inverted_origins(text: str, claim: dict) -> list[str]:
    """Origins named *after* an announcement verb ("..., confirms Epic Games")."""
    window, _ = _claim_attribution_window(text, claim)
    origins: list[str] = []
    for _pi, _si, sent in window:
        for match in _POST_VERB_CUE_RE.finditer(sent):
            origins.append(match.group("origin").strip())
    return origins


def _origins_overlap(left: set[str], right: set[str]) -> bool:
    """True when two origin-name sets name the same source (containment allowed)."""
    for a in left:
        for b in right:
            if a == b or _contains_name(a, b) or _contains_name(b, a):
                return True
    return False


def _token_matches_any(token: object, candidates: Iterable[object], aliases: dict[str, str]) -> bool:
    """True when ``token`` names any origin in ``candidates``."""
    names = _origin_names(token, aliases)
    if not names:
        return False
    return any(_origins_overlap(names, _origin_names(candidate, aliases)) for candidate in candidates)


def _origin_attributed(
    origin: object,
    text: str,
    claim: dict,
    aliases: dict[str, str],
    *,
    entities: list[str] | None = None,
    title: str = "",
    outlet: str = "",
) -> bool:
    """True when the claim's own window attributes it to ``origin``.

    Accepted forms are the nearest cue ("according to X", "X said/reports/..."),
    a first-person self-introduction ("I'm X") and "X data/figures/...". A bare
    mention of the name never counts, and when a later cue names a different
    source the earlier cue no longer carries forward.
    """
    names = _origin_names(origin, aliases)
    if not names:
        return False
    winner = _attribution_winner(
        text, claim, aliases, entities=entities, title=title, outlet=outlet
    )
    if winner and _origins_overlap(names, _origin_names(winner, aliases)):
        return True
    for inverted in _inverted_origins(text, claim):
        if _origins_overlap(names, _origin_names(inverted, aliases)):
            return True
    target = cluster.normalize_title(text)
    for name in names:
        escaped = re.escape(name)
        # A bylined first-person post attributes itself: "I'm Takeshi Yamanaka".
        if re.search(rf"\b(?:i m|i am|my name is)\s+{escaped}\b", target):
            return True
        if re.search(rf"\b{escaped}\s+(?:data|figures|numbers|estimates)\b", target):
            return True
    return False


def _is_product_origin(value: object, entities: list[str] | None) -> bool:
    """True when ``value`` is, or contains, a canonical entity of the story.

    Canonical entities are what a story is about -- game titles, characters,
    platforms -- so they name the subject, not a speaker. An origin equal to or
    containing one ("the Hollow Knight: Silksong game") is not an origin and is
    downgraded. The check is one-way: it does not reject a name that is merely
    part of an entity ("Nintendo" against the entity "Nintendo Switch 2"), and a
    company that makes the product is kept when the byline or affiliation names
    it (the caller passes that exception in).
    """
    key = _origin_key(value)
    if not key:
        return False
    for entity in entities or []:
        entity_key = _origin_key(entity)
        if entity_key and (key == entity_key or _contains_name(key, entity_key)):
            return True
    return False


_PRODUCT_NAMES_CACHE: tuple[tuple[int, int] | None, frozenset[str]] | None = None


def _product_entity_names(path: str | Path | None = None) -> frozenset[str]:
    """Ground-folded canonical names and aliases from ``data/entities.json``.

    Consoles, chip makers and the other entries of the shared entity file: a
    name from here may be the subject of a story but is not a speaker by
    itself. Cached by file mtime/size; a missing file yields an empty set.
    """
    global _PRODUCT_NAMES_CACHE
    resolved = Path(path) if path else cluster.DEFAULT_ENTITIES_PATH
    try:
        stat = resolved.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        _PRODUCT_NAMES_CACHE = (None, frozenset())
        return frozenset()
    if _PRODUCT_NAMES_CACHE is not None and _PRODUCT_NAMES_CACHE[0] == stamp:
        return _PRODUCT_NAMES_CACHE[1]
    names = frozenset(
        folded
        for name in cluster.load_known_names(resolved)
        if (folded := _grounding_normalize(name))
    )
    _PRODUCT_NAMES_CACHE = (stamp, names)
    return names


def _is_cue_subject(text: object, name: object) -> bool:
    """True when ``name`` is the grammatical subject of an attribution cue in ``text``.

    "Rebel Wolves has announced" makes Rebel Wolves the subject of an
    announcement cue, so the sentence itself proves the name speaks;
    "according to Rebel Wolves" does not (a lead cue's source is its object).
    """
    key = _origin_key(name)
    haystack = str(text or "")
    if not key or not haystack:
        return False
    return any(
        _origin_key(match.group("origin")) == key
        for match in _SUBJECT_CUE_RE.finditer(haystack)
    )


def _is_named_cue_subject(text: object, key: str) -> bool:
    """True when the full name ``key`` (folded) is the subject of an attribution cue in ``text``.

    The cue's subject may carry a role before the name ("chief executive Jensen Huang
    said"), so a subject that ends with the whole name counts; a subject that only shares
    a surname does not.
    """
    haystack = str(text or "")
    if not key or not haystack:
        return False
    for match in _SUBJECT_CUE_RE.finditer(haystack):
        origin = _origin_key(match.group("origin"))
        if origin == key or origin.endswith(" " + key):
            return True
    return False


def _names_known_organization(speaker_key: str, folded_key: str) -> bool:
    """True when a speaker names an organization, so it is never the story's product.

    Exact allowlist names and aliases count, and so does a shorter form of one of
    at least two words ("CD Projekt" for "CD Projekt Red"), and a name ending in a
    corporate suffix ("IO Interactive") that is no known product. Single words
    never match by containment, so "Halo" is not "Halo Studios". 007 First Light,
    The Witcher 4 and the PIF/EA merger, 2026-12-20..22: the companies' own
    announcements were rejected as "speaker is a product".
    """
    if not speaker_key:
        return False
    names = load_organizations() | frozenset(load_organization_aliases())
    if speaker_key in names:
        return True
    if len(speaker_key.split()) >= 2 and any(
        _contains_name(name, speaker_key) for name in names
    ):
        return True
    return _has_corporate_suffix(speaker_key) and folded_key not in _product_entity_names()


def _speaker_is_product(
    speaker: object,
    entities: list[str] | None,
    attribution: object,
    story_title: object = "",
    source_text: object = "",
    source_title: object = "",
) -> bool:
    """True when the speaker names the story's lead entity, its title or a product.

    A game title, console or piece of hardware names the subject of the story,
    never a speaker, however the model labelled it. A bare speaker name wholly
    contained in the lead entity or the story title ("Dawnwalker" in "the blood
    of dawnwalker") is the subject too -- but a multi-word name that carries a
    word of its own ("Rebel Wolves" against an entity containing "Wolves") is
    never rejected on containment alone. Two names keep the speaker: a known
    organization (``data/orgs.json``, canonical names and declared aliases) --
    Sony and Valve lead stories of their own -- and a name that is the subject
    of an attribution cue inside the claim's own attribution quote ("Rebel
    Wolves has announced"), where the sentence itself proves the name speaks.
    A name that is only in ``data/entities.json`` (not the lead entity or title)
    is also kept when it is the subject of an attribution cue in ``source_text``.
    """
    key = _grounding_normalize(speaker)
    if not key:
        return False
    lead = _grounding_normalize((entities or [""])[0])
    haystacks = [value for value in (lead, _grounding_normalize(story_title)) if value]
    names_the_subject = any(_grounding_term_in(value, key) for value in haystacks)
    if not names_the_subject and key not in _product_entity_names():
        return False
    speaker_key = _origin_key(speaker)
    if _names_known_organization(speaker_key, key):
        return False
    if _is_cue_subject(attribution, speaker):
        return False
    # A person the story is about still speaks: "Jensen Huang Tells Congress ..." and
    # "Todd Howard says ..." name their speaker in the title (2026-12-01/02, every quote
    # rejected as "speaker is a product"). A full name of two or more words that is no
    # known product and is the subject of an attribution cue in its own source
    # ("chief executive Jensen Huang said") is a voice, not the subject.
    if (
        names_the_subject
        and len(speaker_key.split()) >= 2
        and key not in _product_entity_names()
        and (
            _is_named_cue_subject(source_text, speaker_key)
            # "Pearl Abyss confirms the team is working on ..." (KitGuru, 2026-12-24).
            or _headline_credits_speaker(source_title, {key})
        )
    ):
        return False
    # A name that is only in the shared entity file -- not this story's lead entity or
    # title -- speaks when its own source says it does ("Team Cherry announced ..."): the
    # SEO step saves studios and people there too, and one article naming Team Cherry
    # must not stop every later Team Cherry announcement from counting (PLAN.md stage 6:
    # the subject of an announcement verb is an organization, never a product).
    return names_the_subject or not _is_cue_subject(source_text, speaker)


#: Corporate suffixes: a name whose last word is one of these is an organization
#: even when it is not in ``data/orgs.json`` ("Some New Studio", "Foo Games").
_CORPORATE_SUFFIXES = frozenset({
    "games", "studios", "studio", "interactive", "entertainment", "software",
    "labs", "inc", "inc.", "ltd", "ltd.", "corp", "corp.", "corporation",
    "publishing",
})


def _matches_organization(value: object, organizations: frozenset[str]) -> bool:
    """True when ``value`` names an organization in the allowlist (containment allowed)."""
    key = _origin_key(value)
    if not key:
        return False
    for org in organizations:
        if key == org or _contains_name(key, org) or _contains_name(org, key):
            return True
    return False


def _has_corporate_suffix(value: object) -> bool:
    """True when the last word of ``value`` is a corporate suffix ("... Studios")."""
    words = _origin_key(value).split()
    if not words:
        return False
    return words[-1] in _CORPORATE_SUFFIXES


def _is_organization(
    value: object,
    text: str = "",
    claim: dict | None = None,
    aliases: dict[str, str] | None = None,
    entities: list[str] | None = None,
    organizations: frozenset[str] | None = None,
    *,
    title: str = "",
    outlet: str = "",
) -> bool:
    """True when ``value`` names an organization, not a product or title.

    An organization is a name in the allowlist, a name with a corporate suffix,
    or the grammatical subject of an announcement verb. When ``entities`` are
    given, a name that is a canonical product/title entity is not an
    organization -- unless the allowlist or suffix marks it as one -- so a game
    title the extractor treats as a speaker is still rejected.
    """
    if not _origin_key(value):
        return False
    orgs = load_organizations() if organizations is None else organizations
    if _matches_organization(value, orgs) or _has_corporate_suffix(value):
        return True
    if entities is not None and _is_product_origin(value, entities):
        return False
    if text and claim is not None:
        subjects = _announcement_subjects(
            text, claim, entities=entities, title=title, outlet=outlet
        )
        if subjects and _token_matches_any(
            value, subjects, aliases if aliases is not None else load_origin_aliases()
        ):
            return True
    return False


def _is_first_party_origin(
    origin: object,
    text: str,
    claim: dict,
    aliases: dict[str, str],
    entities: list[str] | None,
    organizations: frozenset[str],
    *,
    title: str = "",
    outlet: str = "",
) -> bool:
    """True when the source attributes the claim to an organization as its owner.

    First party means the organization itself put the news out: the source names
    it as the subject of an announcement verb ("Epic Games announced ...") and
    attributes the claim to it ("according to Epic Games").
    """
    if not _is_organization(
        origin, text, claim, aliases, entities, organizations,
        title=title, outlet=outlet,
    ):
        return False
    return _origin_attributed(
        origin, text, claim, aliases, entities=entities, title=title, outlet=outlet
    )


# --- evidence: a claim's quote and attribution must exist in its source ------

#: Curly quotes, en/em dashes and the ellipsis character, mapped to their plain
#: ASCII forms so a quote copied from a rendered page still matches the source
#: text after both sides are normalized.
_EVIDENCE_TRANSLATION = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201a": "'", "\u201b": "'",
    "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2032": "'", "\u2033": '"',
    "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-", "\u2014": "-",
    "\u2015": "-", "\u2212": "-", "\u2026": "...",
})
_EVIDENCE_MARKDOWN_RE = re.compile(r"[*_`#>]+")


def _normalize_evidence(text: object) -> str:
    """A comparable form of ``text`` for verbatim quote matching.

    Lowercased, with curly quotes/dashes/ellipses straightened, markdown
    emphasis markers stripped and runs of whitespace collapsed to one space, so
    the same words match whether they came from a rendered page or plain text.
    """
    value = str(text or "").translate(_EVIDENCE_TRANSLATION)
    value = _EVIDENCE_MARKDOWN_RE.sub(" ", value)
    value = re.sub(r"\s+", " ", value)
    return value.strip().lower()


_ABSENCE_TOKEN_RE = re.compile(r"[a-z0-9']+")


def _boundary_pattern(phrase: str) -> re.Pattern[str]:
    """A regex matching ``phrase`` (already lowercased) on word boundaries."""
    return re.compile(rf"(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])")


def is_absence_claim(claim: object) -> bool:
    """True when a claim's label or value states the subject has NOT disclosed.

    An absence marker (``hasn't``, ``not yet``, ``no official``) followed within
    ``facts.absence_max_gap_words`` words by a disclosure word (``revealed``,
    ``confirmed``, ``info``) marks the claim. Such a claim is the outlet's own
    report of an absence, never a statement by the subject, so the origin, the
    speaker and the first-party/origin rules must not credit it.
    """
    if not isinstance(claim, dict):
        return False
    text = _normalize_evidence(f"{claim.get('claim', '')} {claim.get('value', '')}")
    if not text:
        return False
    markers, disclosures, gap = absence_config()
    disclosure_set = {
        folded for word in disclosures if (folded := _normalize_evidence(word))
    }
    if not disclosure_set:
        return False
    for marker in markers:
        folded = _normalize_evidence(marker)
        if not folded:
            continue
        for match in _boundary_pattern(folded).finditer(text):
            tokens = _ABSENCE_TOKEN_RE.findall(text[match.end():])[: gap + 1]
            if any(token in disclosure_set for token in tokens):
                return True
    return False


def _normalize_absence_claim(claim: dict) -> dict:
    """Force an absence claim to ``reported``, origin ``unstated``, no speaker.

    Keeps ``rumor`` when the claim already is one. Adds an ``absence`` marker so
    downstream count rules can skip it without re-detecting it.
    """
    if not is_absence_claim(claim):
        return claim
    kind = str(claim.get("kind") or "")
    return {
        **claim,
        "kind": "rumor" if kind == "rumor" else "reported",
        "origin": UNSTATED_ORIGIN,
        "affiliation": "",
        "speaker": "",
        "speaker_type": "none",
        "absence": True,
    }


def apply_absence_rule(claims: list[dict]) -> list[dict]:
    """Return ``claims`` with the absence rule applied to each (claim post-processing)."""
    return [_normalize_absence_claim(claim) for claim in claims]


def _attribution_cue_pattern() -> re.Pattern[str] | None:
    """The boundary pattern matching any of ``facts.attribution_cues``."""
    cues = [_normalize_evidence(cue) for cue in attribution_cues()]
    cues = [cue for cue in cues if cue]
    if not cues:
        return None
    return re.compile(
        r"(?<![a-z0-9])(?:" + "|".join(re.escape(cue) for cue in cues) + r")(?![a-z0-9])"
    )


def _attribution_cue_match(text: str) -> re.Match[str] | None:
    """The leftmost attribution cue occurring in ``text`` (already normalized)."""
    if not text:
        return None
    pattern = _attribution_cue_pattern()
    return pattern.search(text) if pattern is not None else None


def _attribution_has_cue(attribution: str) -> bool:
    """True when an attribution quote carries one of ``facts.attribution_cues``."""
    return _attribution_cue_match(attribution) is not None


#: Negations that turn an attribution into a non-statement. An attribution
#: quote is affirmative only when none of these sits between its start and its
#: first cue: "Activision hasn't revealed" is the outlet's own wording, never
#: an Activision statement. The absence rule covers the same words in a
#: claim's label and value; this covers them in the attribution quote.
_ATTRIBUTION_NEGATIONS = (
    "hasn't", "has not", "have not", "haven't", "didn't", "did not",
    "not yet", "never", "without",
)


def _attribution_is_negated(attribution: str) -> bool:
    """True when a negation sits between the attribution start and its first cue."""
    if not attribution:
        return False
    cue = _attribution_cue_match(attribution)
    if cue is None:
        return False
    prefix = attribution[: cue.start()]
    return any(_contains_name(prefix, neg) for neg in _ATTRIBUTION_NEGATIONS)


def _attribution_names_speaker(attribution: str, names: set[str]) -> bool:
    """True when the attribution names its speaker or corefers back to it.

    The speaker's own name (or an alias) must occur inside the attribution
    quote; a coreference phrase ("the company says") qualifies instead, and
    the grounding rule then decides whether its referent is findable in the
    headline or the sentences before it.
    """
    if not attribution:
        return False
    # The haystack is ground-folded so a speaker spelled with diacritics
    # ("Michał Nowakowski") is found wherever the text writes it ("Michal
    # Nowakowski"); the names themselves are already match keys.
    if any(
        _contains_name(_grounding_normalize(attribution), name) for name in names
    ):
        return True
    cue = _attribution_cue_match(attribution)
    subject = attribution[: cue.start()] if cue is not None else attribution
    subject = subject.strip(" \t.,;:!?")
    # A trailing auxiliary ("the studio has said") stays in the subject
    # window; strip it so the coreference phrase itself is checked.
    subject = re.sub(
        r"\s+(?:has|have|had|is|was|were|been|being|will|would|could|should|may|might|must|did|does|do)\s*$",
        "",
        subject,
    ).strip()
    return _is_coreference_phrase(subject)


_SENTENCE_END_RE = re.compile(r"(?<=[.!?\"])\s+(?=[\"A-Za-z0-9])")


def _attribution_from_layout(source_text: object, quote: str, names: set[str]) -> tuple[str, str]:
    """Credit a quote the extractor left unattributed, from the source's own layout.

    Returns ``(attribution, how)``; ``how`` is "paragraph", "lead_in" or "" (nothing
    credits it). Both forms are the way news and studio blogs print quotes. The
    Dead by Daylight article on Xbox Wire (2026-11-29) had four quotes failed as "no
    attribution cue" because of them.

    * paragraph: the quote's paragraph carries exactly one attribution cue, and that
      cue's window names the speaker. Three sentences of one quotation take their
      credit from the one cue they share: '"I think ... fun he is," reflects Dave
      Richard, Creative Director. "He's an absolute menace ..."'. A paragraph with
      two cues may quote two people, so it credits no one.
    * lead_in: the paragraph is one quotation, from its opening quote mark to its
      closing one, with no cue, and the last sentence of the paragraph before it
      names the speaker. That sentence introduces the quote: 'Principal Killer
      Designer Janick Neveu knew that ...' then '"We knew right from the start ..."'.
    """
    raw = str(source_text or "")
    probe = _normalize_evidence(quote)[:80]
    pattern = _attribution_cue_pattern()
    if not probe or not names or pattern is None:
        return "", ""
    paragraphs = [part for part in re.split(r"\s*\n\s*", raw) if part.strip()]
    for index, paragraph in enumerate(paragraphs):
        text = _normalize_evidence(paragraph)
        if probe not in text:
            continue
        cues = list(pattern.finditer(text))
        if len(cues) == 1:
            window = _attribution_from_quote(text, names)
            return (window, "paragraph") if window else ("", "")
        if cues or index == 0:
            return "", ""
        if not (text.startswith('"') and text.rstrip(" .").endswith('"') and text.count('"') == 2):
            return "", ""
        before = _SENTENCE_END_RE.split(_normalize_evidence(paragraphs[index - 1]))
        last = before[-1] if before else ""
        if last and not last.startswith('"') and any(
            _contains_name(_grounding_normalize(last), name) for name in names
        ):
            return last, "lead_in"
        return "", ""
    return "", ""


def _attribution_from_quote(quote: str, names: set[str]) -> str:
    """The window of ``quote`` naming the speaker and carrying its first cue.

    Used when the model paraphrased the cue ("has confirmed that" where the
    source says "has announced that"): the shortest substring of the found
    quote that contains the speaker's name and an attribution cue becomes the
    attribution quote. The name is matched on ground-folded word tokens so a
    speaker spelled with diacritics is found wherever the text writes it
    ("Michal Nowakowski" matches "Michał Nowakowski"), while the window itself
    stays the source's original words. Empty when the quote names no speaker,
    carries no cue, or the window is negated -- a negated phrase never
    credits a speaker.
    """
    if not quote or not names:
        return ""
    pattern = _attribution_cue_pattern()
    if pattern is None:
        return ""
    tokens = list(re.finditer(r"[\w']+", quote))
    if not tokens:
        return ""
    folded = [_grounding_normalize(match.group(0)) for match in tokens]
    name_at: tuple[int, int] | None = None
    for name in names:
        words = name.split()
        if not words:
            continue
        size = len(words)
        for start in range(len(folded) - size + 1):
            if " ".join(folded[start : start + size]) != name:
                continue
            if name_at is None or start < name_at[0]:
                name_at = (start, start + size - 1)
            break
    if name_at is None:
        return ""
    name_start = tokens[name_at[0]].start()
    name_end = tokens[name_at[1]].end()
    cues = list(pattern.finditer(quote))
    after = [match for match in cues if match.start() >= name_start]
    before = [match for match in cues if match.end() <= name_start]
    if after:
        cue_match = after[0]
    elif before:
        cue_match = before[-1]
    else:
        return ""
    window = quote[min(name_start, cue_match.start()): max(name_end, cue_match.end())]
    if _attribution_is_negated(window):
        return ""
    return window


def _speaker_short_key(speaker: object, speaker_type: str) -> str:
    """The short form of a claim's speaker: a surname or a suffix-free name.

    "Jeff Fisher" is cited as "Fisher" as often as by its full name, and
    "Rebel Wolves Studios" as "Rebel Wolves", so both short forms match the
    speaker's sentences; a single-word speaker has no short form and an
    organization keeps its full name when no corporate suffix closes it.
    """
    words = _origin_key(speaker).split()
    if len(words) < 2:
        return ""
    if speaker_type == "person":
        return words[-1]
    if speaker_type == "organization" and words[-1] in _CORPORATE_SUFFIXES:
        return " ".join(words[:-1])
    return ""


def _short_key_has_one_holder(short: str, own: str, sheet_speakers: object) -> bool:
    """True when exactly one speaker string of the sheet can claim ``short``.

    "Fisher said" is ambiguous when two Fishers are in the story, so the short
    form is dropped then and only the full name credits its speaker; identical
    repeats of the one speaker string count as one holder.
    """
    holders: set[str] = set()
    for raw in sheet_speakers or ():
        key = _origin_key(str(raw or ""))
        if not key:
            continue
        if key == own or key == short:
            holders.add(key)
            continue
        words = key.split()
        if len(words) >= 2 and words[-1] == short:
            holders.add(key)
        elif (
            len(words) >= 2
            and words[-1] in _CORPORATE_SUFFIXES
            and " ".join(words[:-1]) == short
        ):
            holders.add(key)
    return len(holders) == 1


def _evidence_speaker_names(
    speaker: object,
    aliases: dict[str, str],
    *,
    speaker_type: str = "",
    sheet_speakers: object = None,
) -> set[str]:
    """Every match key that identifies a claim's speaker.

    The speaker's own form plus its aliases as before; a person also matches
    by its surname and an organization by its name without a corporate suffix,
    so a sentence writing only "Fisher" or "Rebel Wolves" still credits "Jeff
    Fisher" or "Rebel Wolves Studios". ``sheet_speakers`` is the set of speaker
    strings the sheet holds: verification passes it and then the short form is
    added only when exactly one of them derives it, so a surname shared by two
    speakers never credits the wrong one; citation, seeing one source, always
    adds it and verification is the gate that can still refuse it.
    """
    names = set(_origin_names(speaker, aliases))
    own = _origin_key(speaker)
    if own:
        names.add(own)
    short = _speaker_short_key(own, speaker_type)
    if short and (
        sheet_speakers is None or _short_key_has_one_holder(short, own, sheet_speakers)
    ):
        names.add(short)
    return names


def _evidence_speaker_grounded(
    source_text: str,
    headline: str,
    attribution: str,
    names: set[str],
) -> bool:
    """True when the speaker is named by its own attribution or just before it.

    Grounded when the speaker's name appears in the attribution quote itself, or
    -- for a pronoun/common-noun attribution ("the company says") -- in the
    headline or in the same paragraph within three sentences before the sentence
    that carries the attribution quote.
    """
    if not names:
        return False
    # Ground-folded haystacks so a diacritic speaker name is found whether the
    # text keeps the diacritics or not; the windows stay verbatim for the
    # containment check below.
    if attribution and any(
        _contains_name(_grounding_normalize(attribution), name) for name in names
    ):
        return True
    if headline and any(
        _contains_name(_grounding_normalize(headline), name) for name in names
    ):
        return True
    if not attribution:
        return False
    normalized = {
        (pi, si): _normalize_evidence(sent)
        for pi, si, sent in _sentences_with_positions(source_text)
    }
    for pi, si, _sent in _sentences_with_positions(source_text):
        if attribution not in _normalize_evidence(_sent):
            continue
        window = [
            text for (p, s), text in normalized.items() if p == pi and si - 3 <= s <= si - 1
        ]
        return any(
            any(_contains_name(_grounding_normalize(text), name) for name in names)
            for text in window
        )
    return False


#: Announcement verbs whose grammatical subject in a headline is the
#: organization that put the news out ("Acme Games announces the Acme X1").
#: Used by the ``headline_announcement`` attribution mode; both the present and
#: past forms are listed so a headline reads the same either way.
_HEADLINE_ANNOUNCEMENT_VERBS = (
    "announces", "announced", "launches", "launched", "unveils", "unveiled",
    "reveals", "revealed", "introduces", "introduced", "confirms", "confirmed",
    "releases", "released", "opens", "opened", "adds", "added",
)


def _has_press_release_marker(source_title: object, source_text: object) -> bool:
    """True when the title or text carries a configured press-release marker."""
    haystack = f"{_normalize_evidence(source_title)} {_normalize_evidence(source_text)}"
    return any(
        _normalize_evidence(marker) in haystack
        for marker in press_release_markers()
        if _normalize_evidence(marker)
    )


def _headline_announces_speaker(headline: str, names: set[str]) -> bool:
    """True when a speaker name is the subject of an announcement verb.

    ``headline`` is already normalized (lowercased); a name qualifies when it
    sits directly before an announcement verb, allowing up to two lowercase
    adverbs between them ("Acme Games officially announces ...").
    """
    if not headline or not names:
        return False
    # Ground-folded so a diacritic name matches the headline's spelling, and
    # so punctuation between the name and the verb never blocks the match.
    text = _grounding_normalize(headline)
    if not text:
        return False
    verb_re = "|".join(sorted(set(_HEADLINE_ANNOUNCEMENT_VERBS), key=len, reverse=True))
    for name in names:
        if re.search(
            rf"\b{re.escape(name)}\b(?:\s+[a-z]+){{0,2}}\s+(?:{verb_re})\b",
            text,
        ):
            return True
    return False


#: The two verbs that make a headline's subject the source of its news. Narrower than
#: :data:`_HEADLINE_ANNOUNCEMENT_VERBS`: a game also "launches", "adds" or "reveals".
_HEADLINE_CREDIT_VERBS = r"(?:confirms|confirmed|announces|announced)"


def _headline_credits_speaker(headline: object, names: set[str]) -> bool:
    """True when a headline opens with "<speaker> confirms/announces ..."."""
    text = _grounding_normalize(headline)
    return bool(text) and any(
        re.match(rf"{re.escape(name)}\s+(?:(?:has|have|officially|finally)\s+){{0,2}}{_HEADLINE_CREDIT_VERBS}\b", text)
        for name in names
        if name
    )


def _headline_attribution(claim: dict, headline: str, names: set[str]) -> str:
    """The outlet's own headline as attribution, when it credits the speaker with this claim.

    "Pearl Abyss confirms the team is working on a brand new MMO ..." is the outlet
    saying who the news comes from. It credits only the claim the headline states: most
    of the claim's content words must be in the headline and all its numbers.
    """
    if not _headline_credits_speaker(headline, names):
        return ""
    value = str(claim.get("value") or "")
    words, stated = _topic_words(value), _topic_words(headline)
    if len(words) < 3 or len(words & stated) < 0.7 * len(words):
        return ""
    numbers = set(re.findall(r"\d+(?:[.,]\d+)*", value))
    return headline if numbers <= set(re.findall(r"\d+(?:[.,]\d+)*", headline)) else ""


def _source_owner_names(
    source_owner: object, source_name: object, aliases: dict[str, str]
) -> set[str]:
    """Match keys for the organization(s) that own the source site.

    The owner slug ("microsoft"), the source's own name ("Xbox Wire") and any
    known organization (:func:`load_organizations`) contained in either are all
    collected under :func:`_origin_key`, plus their aliases.
    """
    keys: set[str] = set()
    organizations = load_organizations()
    for value in (source_owner, source_name):
        if value is None:
            continue
        key = _origin_key(value)
        if not key:
            continue
        keys.add(key)
        keys |= _origin_names(value, aliases)
        keys.update(org for org in organizations if _contains_name(key, org))
    return {name for name in keys if name}


def _evidence_attribution_mode(
    *,
    attribution_found: bool,
    source_tier: object,
    owner_names: set[str],
    names: set[str],
    headline: str,
    source_title: object,
    source_text: object,
) -> str:
    """The way a claim's speaker is credited, one of the four attribution modes.

    * ``explicit`` -- the claim's attribution quote is present and found.
    * ``first_party_site`` -- a tier-1 source whose speaker is the organization
      that owns the site; its own post speaks for itself.
    * ``headline_announcement`` -- the speaker is an organization named as the
      subject of an announcement verb in the headline, and the source is tier-1
      or carries a press-release marker.
    * ``none`` -- nothing credits the speaker.
    """
    if attribution_found:
        return "explicit"
    try:
        tier = int(source_tier) if source_tier is not None else 0
    except (TypeError, ValueError):
        tier = 0
    if tier == 1 and names and names & owner_names:
        return "first_party_site"
    if names and _headline_announces_speaker(headline, names):
        if tier == 1 or _has_press_release_marker(source_title, source_text):
            return "headline_announcement"
    return "none"


def verify_evidence(
    claim: dict,
    source_text: object,
    source_title: object = "",
    source_outlet: object = "",
    config: dict | None = None,
    *,
    aliases: dict[str, str] | None = None,
    entities: list[str] | None = None,
    source_tier: object = None,
    source_owner: object = None,
    story_title: object = "",
    sheet_speakers: object = None,
) -> dict[str, Any]:
    """Check one claim's stored quote and attribution against its own source.

    Pure for a fixed set of inputs: it reads nothing but its arguments (aliases,
    entities and the anonymous vocabulary override ``config``/defaults). Every
    field is answered independently so a sheet can show exactly which rule a
    claim failed:

    * ``quote_found`` / ``attribution_found`` -- the claim's ``quote`` and
      ``attribution_quote`` occur verbatim in the source text or, for the
      attribution, the source title (after the normalization in
      :func:`_normalize_evidence`). An attribution additionally must carry an
      attribution cue, name its speaker (or corefer back to it) and be
      affirmative; when it is not found verbatim, a window of the found quote
      that names the speaker and carries a cue repairs it and sets
      ``repaired_attribution``.
    * ``attribution_mode`` -- how the speaker is credited: ``explicit`` (the
      attribution quote is found), ``first_party_site`` (a tier-1 source whose
      speaker is the organization that owns the site), ``headline_announcement``
      (the speaker is the subject of an announcement verb in the headline and
      the source is tier-1 or carries a press-release marker) or ``none``.
    * ``speaker_grounded`` -- the speaker is named by the attribution quote, or
      (for a pronoun/noun attribution) by the headline or a sentence within
      three before it in the same paragraph. A first-party own-site or headline
      announcement grounds its speaker by naming it in the title.
    * ``anonymous`` -- the speaker is an unnamed descriptor ("people familiar
      with the matter"), using the same closed vocabulary as origin checking.
    * ``self_reference`` -- the speaker is the publishing outlet itself; never
      set in ``first_party_site`` mode, where the speaker owns the site.
    * ``product`` -- the speaker names a product, title or piece of software and
      is not labeled an organization or person.

    ``ok`` is true only when the quote is found, the speaker is grounded and not
    anonymous, self-referential or a product, and the speaker is credited either
    by an attribution quote or by one of the first-party/headline modes.
    ``reason`` is the first failed rule, or ``""`` when ``ok`` is true.
    """
    if aliases is None:
        aliases = load_origin_aliases()
    if entities is None:
        entities = []

    text = _normalize_evidence(source_text)
    headline = _normalize_evidence(source_title)
    quote = _normalize_evidence(claim.get("quote"))
    attribution = _normalize_evidence(claim.get("attribution_quote"))
    speaker = str(claim.get("speaker") or "").strip()
    speaker_type = _normalize_speaker_type(claim.get("speaker_type"))

    names = (
        _evidence_speaker_names(
            speaker, aliases, speaker_type=speaker_type, sheet_speakers=sheet_speakers
        )
        if speaker
        else set()
    )
    absence = is_absence_claim(claim)

    # The claim's cited ids name this source's numbered sentences: every
    # cited body sentence must occur in the source text and a cited S0 in its
    # title, each checked separately so non-adjacent citations never need to
    # be contiguous. An older claim that cites no ids is checked as the
    # whole literal quote it stored.
    cited_ids = _sentence_ids(claim.get("quote_ids"))
    if cited_ids:
        numbered = _numbered_sentences(source_text, source_title)
        quote_found = bool(quote)
        for index in cited_ids:
            if not (0 <= index < len(numbered)) or not numbered[index]:
                quote_found = False
                break
            sentence = _normalize_evidence(numbered[index])
            if not sentence or sentence not in (headline if index == 0 else text):
                quote_found = False
                break
    else:
        quote_found = bool(quote) and quote in text
    attribution_found = bool(attribution) and (attribution in text or attribution in headline)
    # Paraphrase repair: when the model's attribution quote is not in the
    # source but the found quote itself names the speaker and carries a cue
    # ("Rebel Wolves has announced that ..."), that substring of the quote
    # becomes the attribution and the entry is flagged repaired. A negated
    # attribution or a quote without a cue is never repaired.
    repaired_attribution = False
    if attribution and not attribution_found and quote_found and not absence:
        repaired = _attribution_from_quote(quote, names)
        if repaired:
            attribution = repaired
            attribution_found = True
            repaired_attribution = True
    # The extractor gave the quote no attribution at all: the source's own layout
    # may still credit it (see _attribution_from_layout). The paragraph form keeps
    # the cue, so the hardening below still checks it; the lead-in form is checked
    # by its own rules and is accepted after the hardening.
    lead_in = ""
    if not attribution and quote_found and not absence and names:
        filled, how = _attribution_from_layout(source_text, quote, names)
        if how == "paragraph":
            attribution = filled
            attribution_found = True
            repaired_attribution = True
        elif how == "lead_in":
            lead_in = filled
        elif speaker_type == "organization":
            # Checked by its own rules, so it is accepted after the hardening too.
            lead_in = _headline_attribution(claim, headline, names)
    # Attribution hardening: a quote only credits a speaker when it carries an
    # attribution cue, names that speaker (or corefers back to it) and is
    # affirmative: no negation between its start and its first cue. An
    # attribution that sits inside the claim's own sentence is accepted.
    # "Activision hasn't revealed" is the outlet's own wording, not a speaker.
    # A first-party own-site post or a headline announcement credits its speaker
    # through its mode, so it never needs the cue.
    if attribution_found and not _attribution_has_cue(attribution):
        attribution_found = False
    if attribution_found and not _attribution_names_speaker(attribution, names):
        attribution_found = False
    if attribution_found and _attribution_is_negated(attribution):
        attribution_found = False
    if lead_in and not attribution_found:
        attribution = lead_in
        attribution_found = True
        repaired_attribution = True

    if absence:
        attribution_found = False

    owner_names = _source_owner_names(source_owner, source_outlet, aliases)
    mode = _evidence_attribution_mode(
        attribution_found=attribution_found,
        source_tier=source_tier,
        owner_names=owner_names,
        names=names,
        headline=headline,
        source_title=source_title,
        source_text=source_text,
    )
    # In headline_announcement mode the speaker is named in the title; in
    # first_party_site mode the speaker is the site's own owner, so the source
    # speaks for itself and a name need not appear in the body.
    anonymous = bool(speaker) and _is_anonymous_origin(speaker, aliases)
    self_reference = (
        bool(speaker)
        and mode != "first_party_site"
        and _is_publication(speaker, {"source_name": source_outlet})
    )
    product = (
        bool(speaker)
        and (
            (
                speaker_type not in ("organization", "person")
                and (
                    _is_document_or_product(_origin_key(speaker))
                    or _is_product_origin(speaker, entities)
                )
            )
            # Even labelled an organization, a speaker that names the story's
            # lead entity or a known product names the subject, not a voice.
            or _speaker_is_product(
                speaker, entities, claim.get("attribution_quote"), story_title, source_text,
                source_title,
            )
        )
    )
    if mode == "first_party_site":
        speaker_grounded = bool(names)
    else:
        speaker_grounded = bool(names) and _evidence_speaker_grounded(
            str(source_text or ""), headline, attribution, names
        )

    no_attr_needed = mode in ("first_party_site", "headline_announcement")
    if absence:
        reason = "absence claim"
    elif not quote:
        reason = "quote missing"
    elif not quote_found:
        reason = "quote not found"
    elif anonymous:
        reason = "speaker is anonymous"
    elif self_reference:
        reason = "source cites itself"
    elif product:
        reason = "speaker is a product"
    elif not no_attr_needed and not attribution:
        # The extractor gave the claim no attribution at all: say which side of
        # the gap is missing -- the speaker's name, or the cue that would have
        # credited it.
        reason = "no named speaker" if not speaker else "no attribution cue"
    elif not no_attr_needed and not attribution_found:
        reason = "attribution quote not found"
    elif not speaker_grounded:
        reason = "speaker not grounded"
    else:
        reason = ""

    ok = (
        quote_found
        and speaker_grounded
        and (attribution_found or no_attr_needed)
        and not absence
        and not anonymous
        and not self_reference
        and not product
    )
    return {
        "quote_found": quote_found,
        "attribution_found": attribution_found,
        "repaired_attribution": repaired_attribution,
        "attribution_mode": mode,
        "speaker_grounded": speaker_grounded,
        "anonymous": anonymous,
        "self_reference": self_reference,
        "product": product,
        "ok": ok,
        "reason": reason,
    }


def _min_first_party_sources() -> int:
    """How many independent sources the first-party rule requires (configurable)."""
    value = load_config().get("facts", {}).get("min_first_party_sources")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_MIN_FIRST_PARTY_SOURCES
    return max(1, int(value))


def _confirmation_mode() -> str:
    """The configured confirmation mode, defaulting to ``shadow`` when unknown."""
    value = str(
        (load_config().get("facts") or {}).get(
            "confirmation_mode", DEFAULT_CONFIRMATION_MODE
        )
    ).strip().lower()
    return value if value in CONFIRMATION_MODES else DEFAULT_CONFIRMATION_MODE


def _first_party_origins(
    claims: list[dict],
    by_url: dict[str, dict],
    aliases: dict[str, str],
    entities: list[str] | None,
    *,
    corroborating: list[dict] | None = None,
) -> tuple[list[str], dict[str, str], set[str]]:
    """First-party organizations among ``claims``, with their source owners.

    Returns ``(organizations, source_org, owners)``: the canonical organization
    names seen in :data:`FIRST_PARTY_KINDS` claims, the organization each source
    attributed its claim to, and the set of distinct owners backing them. A
    source must have its own text carrying the attribution, and an outlet that
    is merely reporting about someone else never counts. ``corroborating`` names
    other sources' claims that corroborate the central fact; they count as those
    sources stating the central fact, using their own origin and kind.
    """
    organizations = load_organizations()
    orgs_seen: list[str] = []
    source_org: dict[str, str] = {}
    owners: set[str] = set()
    for claim in [*(claims or []), *(corroborating or [])]:
        if claim.get("absence") or is_absence_claim(claim):
            continue
        if claim.get("kind") not in FIRST_PARTY_KINDS:
            continue
        url_key = _source_url_key(claim.get("source_url"))
        source = by_url.get(url_key) or {}
        text = str(source.get("text") or "")
        if not text:
            continue
        source_title = str(source.get("title") or "")
        source_outlet = str(source.get("source_name") or "")
        for token in str(claim.get("origin") or "").split(";"):
            token = token.strip()
            if not token or _origin_key(token) == UNSTATED_ORIGIN:
                continue
            if _is_publication(token, source):
                continue
            if not _is_first_party_origin(
                token, text, claim, aliases, entities, organizations,
                title=source_title, outlet=source_outlet,
            ):
                continue
            canonical = canonicalize_origin(token, aliases)
            if canonical == UNSTATED_ORIGIN:
                continue
            if canonical not in orgs_seen:
                orgs_seen.append(canonical)
            source_org[url_key] = canonical
            owner = _origin_key(source.get("owner")) or url_key
            owners.add(owner)
    return sorted(orgs_seen), source_org, owners


def _source_url_key(url: object) -> str:
    """Match key for a source URL: scheme/host lowercased, ``www.`` and fragment
    dropped, trailing slash ignored.

    A claim's ``source_url`` must find the gathered source it was extracted from
    even when the two differ only in casing, a trailing slash or a fragment;
    otherwise the origin is verified against no text and wrongly downgraded.
    """
    return normalize_url(str(url or "")).rstrip("/")


def _sources_by_url(sources: list[dict]) -> dict[str, dict]:
    """Gathered sources keyed by :func:`_source_url_key` for claim lookup."""
    by_url: dict[str, dict] = {}
    for source in sources:
        key = _source_url_key(source.get("link"))
        if key:
            by_url[key] = source
    return by_url


def _select_sources(sources: list[dict], max_sources: int | None) -> list[dict]:
    """The sources to extract from, capped and reduced to distinct owners.

    A candidate with many sources is capped so one story cannot spend the whole
    model-call budget. Sources are ranked by tier (tier-1 first), a single best
    source per distinct owner is taken, and any remaining slots go to the
    longest texts. The chosen sources are returned in their original order, so
    extraction and every downstream positional assumption stay stable.
    """
    if max_sources is None or max_sources <= 0 or len(sources) <= max_sources:
        return list(sources)

    def _tier(source: dict) -> int:
        try:
            return int(source.get("tier") or 99)
        except (TypeError, ValueError):
            return 99

    def _rank(pair: tuple[int, dict]) -> tuple[int, int, int]:
        index, source = pair
        return (_tier(source), -len(str(source.get("text") or "")), index)

    ordered = sorted(enumerate(sources), key=_rank)
    chosen: list[int] = []
    seen_owners: set[str] = set()
    for index, source in ordered:
        owner = _origin_key(source.get("owner")) or _source_url_key(source.get("link"))
        if owner in seen_owners:
            continue
        seen_owners.add(owner)
        chosen.append(index)
        if len(chosen) >= max_sources:
            break
    if len(chosen) < max_sources:
        for index, _source in ordered:
            if index in chosen:
                continue
            chosen.append(index)
            if len(chosen) >= max_sources:
                break
    return [sources[index] for index in sorted(chosen)]


def resolve_claim_origins(
    claims: list[dict],
    sources: list[dict],
    *,
    aliases: dict[str, str] | None = None,
    story_id: str = "",
    entities: list[str] | None = None,
    downgrades: list[dict] | None = None,
    attribution_traces: list[dict] | None = None,
) -> list[dict]:
    """Canonicalize each claim's origin and drop any its source never names.

    Each ``;``-separated origin token is canonicalized, then checked against the
    text of the claim's own source. A token the text does not mention is removed
    and the downgrade is logged; a token the text mentions but does not attribute
    to the claim (its sentence carries no "according to X" / "X said" link) is
    removed too, so a speaker named only elsewhere in a long article never
    vouches for this claim. When no token survives, the origin becomes
    :data:`UNSTATED_ORIGIN`. A token that is a canonical entity of the story
    (``entities``: a game, character or platform) is a subject, not a speaker,
    and is downgraded the same way -- unless the byline or the claim's
    affiliation names it, which marks it as the company that makes the product.
    The claim's ``affiliation`` (the organization a person speaks for) is
    canonicalized the same way and dropped when its own source text never names
    it. No other claim field is touched.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    by_url = _sources_by_url(sources)
    resolved: list[dict] = []
    # Per-source tallies of why origins were dropped, so the run logs one summary
    # line per source instead of one warning per token. The individual verdicts
    # are still collected (``downgrades``) for the sheet, so nothing is lost.
    per_source: dict[str, dict] = {}
    for claim in claims:
        if is_absence_claim(claim):
            # An absence claim is the outlet's own report of what a subject has
            # not said: it never carries that subject's origin or speaker, no
            # matter what the extractor put in the fields.
            resolved.append(_normalize_absence_claim(claim))
            continue
        source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
        text = str(source.get("text") or "")
        source_title = str(source.get("title") or "")
        source_outlet = str(source.get("source_name") or "")
        claim_url = claim.get("source_url")
        source_key = _source_url_key(claim_url)
        byline_name, byline_org = _extract_byline(text)
        byline_org_key = _origin_key(byline_org)
        speaker_org_keys = {
            key
            for key in (byline_org_key, _origin_key(claim.get("affiliation")))
            if key
        }
        speech_subjects = _speech_subjects(
            text, claim, entities=entities, title=source_title, outlet=source_outlet
        )
        kept: list[str] = []

        def _record(token: str, reason: str) -> None:
            tally = per_source.setdefault(source_key, {"url": claim_url, "reasons": Counter()})
            tally["reasons"][reason] += 1
            if downgrades is not None:
                downgrades.append({"source_url": claim_url, "origin": token, "reason": reason})

        for token in str(claim.get("origin") or "").split(";"):
            token = token.strip()
            token_key = _origin_key(token)
            if not token_key or token_key == UNSTATED_ORIGIN:
                continue
            # A person who is the subject of a speech verb ("Dan Houser says…")
            # stays a speaker even when their name is also a headline entity;
            # an announcement verb never rescues a game, character or platform.
            speech_person = _token_matches_any(token, speech_subjects, aliases)
            reason = ""
            if _is_anonymous_origin(token, aliases):
                reason = "anonymous source"
            elif (
                _is_product_origin(token, entities)
                and token_key not in speaker_org_keys
                and not speech_person
                and not _is_organization(
                    token, text, claim, aliases, entities,
                    title=source_title, outlet=source_outlet,
                )
            ):
                reason = "product or title"
            elif not _origin_in_text(token, text, aliases):
                reason = "not named in the source text"
            elif not _origin_attributed(
                token, text, claim, aliases,
                entities=entities, title=source_title, outlet=source_outlet,
            ):
                # The name appears in the article but not as the producer of
                # this claim (e.g. it speaks about a different fact). Crediting
                # it would conflate two statements, so it is downgraded.
                reason = "not attributed"
            if reason:
                # An outlet naming itself (usually the extractor mistaking the
                # publisher for the speaker) is a self-reference, not a genuine
                # attribution gap, so it is dropped quietly.
                if _is_publication(token, source):
                    reason = "outlet self-reference"
                elif reason == "not attributed" and attribution_traces is not None:
                    tally = per_source.setdefault(
                        source_key, {"url": claim_url, "reasons": Counter()}
                    )
                    traced = int(tally.get("traced") or 0)
                    if traced < 20:
                        attribution_traces.append(
                            _attribution_trace_entry(
                                claim, token, text, aliases,
                                entities=entities, title=source_title,
                                outlet=source_outlet,
                            )
                        )
                        tally["traced"] = traced + 1
                _record(token, reason)
                continue
            canonical = canonicalize_origin(token, aliases)
            if canonical not in kept:
                kept.append(canonical)
        origin = "; ".join(kept) if kept else UNSTATED_ORIGIN
        # A company's own bylined post speaks for itself: a tier-1 own-site post
        # with a byline self-attributes ("I'm <Name>, <role> at <Company>"), so
        # its unattributed claims are not left unstated. An outlet that merely
        # uses "we"/"I" never self-attributes through this path.
        if origin == UNSTATED_ORIGIN:
            self_origin = _self_attribution(text, source, byline_name, byline_org, aliases)
            if self_origin and self_origin != UNSTATED_ORIGIN:
                origin = self_origin
        affiliation = _normalize_affiliation(claim.get("affiliation"))
        if affiliation and _is_publication(affiliation, source):
            # The extractor named the publishing outlet, not the speaker's
            # organization; the byline's own organization is the real one.
            affiliation = byline_org
        if (
            affiliation
            and _is_product_origin(affiliation, entities)
            and _origin_key(affiliation) != byline_org_key
            and not _is_organization(affiliation, text, claim, aliases, entities)
        ):
            # A game title can never be the organization a person speaks for.
            affiliation = ""
        if affiliation and _origin_in_text(affiliation, text, aliases):
            canonical_affiliation = canonicalize_origin(affiliation, aliases)
            if canonical_affiliation == UNSTATED_ORIGIN:
                canonical_affiliation = ""
        else:
            canonical_affiliation = ""
        new_claim = {
            **claim,
            "origin": origin,
            "affiliation": canonical_affiliation,
        }
        if (
            str(new_claim.get("kind") or "").strip().lower() == "statement"
            and str(new_claim.get("origin") or "").strip().lower() == UNSTATED_ORIGIN
        ):
            speaker = str(new_claim.get("speaker") or "").strip()
            speaker_type = str(new_claim.get("speaker_type") or "").strip().lower()
            if not speaker or speaker_type in ("", "none", "anonymous"):
                new_claim = {**new_claim, "kind": "reported"}
                new_claim["kind_changed"] = "statement->reported (no named speaker)"
        resolved.append(new_claim)
    # One summary line per source. A source whose only drops are its own
    # self-references is logged at INFO; a genuine attribution gap (unattributed
    # or unnamed) stays a WARNING so it is not missed.
    for tally in per_source.values():
        reasons = tally["reasons"]
        quiet = all(reason == "outlet self-reference" for reason in reasons)
        parts = ", ".join(
            f"{count} {reason}" for reason, count in sorted(reasons.items())
        )
        logger.log(
            logging.INFO if quiet else logging.WARNING,
            "story %s: %d origin(s) downgraded for %s (%s)",
            story_id or "?",
            sum(reasons.values()),
            tally["url"],
            parts,
        )
    return resolved



# --- merging duplicate claims across sources ---------------------------------


def _claim_key(claim: dict) -> str:
    """Normalized claim text: the key that identifies one fact across sources.

    Sources word the same fact differently, but the extractor is told to state
    the same claim the same way; two claims whose normalized text matches are
    the same fact and must be merged into one.
    """
    text = re.sub(r"[\W_]+", " ", str(claim.get("claim", "")).lower()).strip()
    return re.sub(r"\s+", " ", text)


_MONTHS = frozenset({
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
})

_STOP_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "been", "being", "by", "does",
    "for", "from", "in", "into", "is", "it", "its", "not", "of", "on", "or",
    "says", "said", "say", "that", "the", "this", "to", "was", "were", "will",
    "with",
})


def _word_tokens(text: str) -> set[str]:
    """Lowercased alphanumeric word tokens of ``text``."""
    return set(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def _stem(word: str) -> str:
    """Very light suffix stemmer: testing/test/modes/mode all count together."""
    for suffix, length in (("ing", 3), ("ed", 2), ("es", 2), ("s", 1)):
        if len(word) > length and word.endswith(suffix):
            return word[:-length] or word
    return word


def _topic_words(text: str) -> set[str]:
    """Stemmed content words of a claim, excluding stop words, months and numbers."""
    words: set[str] = set()
    for token in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if token in _STOP_WORDS or token in _MONTHS or token.isdigit():
            continue
        if re.match(r"^\d", token):
            continue
        words.add(_stem(token))
    return words


def _value_key_tokens(value: str) -> set[str]:
    """Key tokens in a value: month names and numbers, ordinals stripped.

    "13th to 20th October" yields {13, 20, october}; "October 13" yields
    {october, 13}, so the two values share a figure and can merge, while
    "October 12" shares only the month with "October 13" and stays separate.
    """
    return _figure_and_month_tokens(value)


#: A figure with its scale: "431,000", "8.5", "4m", "4 million", "2.5bn".
_FIGURE_RE = re.compile(
    r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?"
    r"(?:(?:st|nd|rd|th)\b|(k|m|mn|bn)\b|\s?(thousand|million|billion)\b)?",
    re.IGNORECASE,
)
_FIGURE_SCALES = {
    "k": 10**3, "thousand": 10**3, "m": 10**6, "mn": 10**6, "million": 10**6,
    "bn": 10**9, "billion": 10**9,
}


def _figure_and_month_tokens(text: object) -> set[str]:
    """Month names and figures, each figure one normalized token.

    "431,000" is 431000 and "8.5" is 8.5, never "431" + "000" or "8" + "5":
    split pieces made "431,000" and "833,000" share "000" (so they never
    conflicted) and "8.5 million" share "5" with "PlayStation 5" (so a Resident
    Evil sales figure merged into a Phantom Blade fact). The scale is part of
    the figure, so "4m", "4 million" and "4,000,000" are one token. Ordinals
    ("13th") keep their number. A dot or comma that is not part of a number
    ("v1.2", "1,2,3") separates figures as before.
    """
    raw = str(text or "").lower()
    tokens: set[str] = {word for word in re.findall(r"[a-z]+", raw) if word in _MONTHS}
    for match in _FIGURE_RE.finditer(raw):
        whole, fraction, suffix, word = match.groups()
        number = whole.replace(",", "") + (fraction or "")
        scale = _FIGURE_SCALES.get((suffix or word or "").lower(), 1)
        try:
            value = Decimal(number) * scale
        except InvalidOperation:
            continue
        tokens.add(format(value.normalize(), "f"))
    return tokens


#: A number that is part of a name: "PlayStation 5", "RTX 5090", "Modern
#: Warfare 4" (a capitalized word, then the number, then no scale word).
_NAME_NUMBER_RE = re.compile(
    r"\b([A-Z][\w'-]*)\s(\d+)\b(?!\s?(?:k|m|mn|bn|thousand|million|billion|%)\b|[.,]\d)"
)


def _name_numbers(text: str) -> set[str]:
    """Numbers that name a product rather than state a figure.

    Two claims sharing "PlayStation 5" share a platform, not a fact, so these
    numbers never count as the shared figure a merge needs. A month ("October
    13") is a date, not a name, and keeps its day.
    """
    return {
        number
        for word, number in _NAME_NUMBER_RE.findall(str(text or ""))
        if word.lower() not in _MONTHS
    }


def _figures_agree(a: set[str], b: set[str]) -> bool:
    """True when some figure of ``a`` equals one of ``b`` or rounds to it.

    Figures of 1,000 or more within 1% are the same figure stated at different
    precision ("833,000" and "833,921"); smaller figures must match exactly.
    """
    for x in a:
        for y in b:
            if x == y:
                return True
            try:
                dx, dy = Decimal(x), Decimal(y)
            except InvalidOperation:
                continue
            if min(dx, dy) >= 1000 and abs(dx - dy) <= max(dx, dy) / 100:
                return True
    return False


def _title_key_tokens(title: str) -> set[str]:
    """Month names and digit runs of a headline, split at commas and dots.

    The headline measures compare these against claim words split the same
    way ("168,000" as "168" + "000"), so they keep the split form.
    """
    tokens: set[str] = set()
    for token in re.findall(r"[a-z0-9]+", str(title or "").lower()):
        if token in _MONTHS:
            tokens.add(token)
            continue
        digits = re.match(r"^\d+", token)
        if digits:
            tokens.add(digits.group(0))
    return tokens


def _story_entities(entities: Optional[Iterable[str]] = None) -> set[str]:
    if not entities:
        return set()
    return {str(entity).strip() for entity in entities if str(entity).strip()}


def _entity_tokens(entities: set[str]) -> set[str]:
    tokens: set[str] = set()
    for entity in entities:
        for token in _word_tokens(cluster.strip_diacritics(entity)):
            if token in _STOP_WORDS or token in _MONTHS or token.isdigit():
                continue
            tokens.add(_stem(token))
    return tokens


def _entity_alias_tokens(entities: set[str]) -> set[str]:
    tokens: set[str] = set()
    for entity in entities:
        for alias in entity_aliases(entity):
            for token in _word_tokens(cluster.strip_diacritics(alias)):
                if token in _STOP_WORDS or token in _MONTHS or token.isdigit():
                    continue
                tokens.add(_stem(token))
    return tokens


def _entity_figures(entities: set[str]) -> set[str]:
    """Digit figures that belong to an entity's name or alias ("5090" in "RTX 5090")."""
    figures: set[str] = set()
    for entity in entities:
        for name in (entity, *entity_aliases(entity)):
            figures |= {token for token in _value_key_tokens(name) if token.isdigit()}
    return figures


def _content_words_no_entities(text: str, entities: set[str]) -> set[str]:
    entity_tokens = _entity_tokens(entities) | _entity_alias_tokens(entities)
    words: set[str] = set()
    for token in _word_tokens(cluster.strip_diacritics(text)):
        if token in _STOP_WORDS or token in _MONTHS or token.isdigit():
            continue
        stemmed = _stem(token)
        if stemmed in entity_tokens:
            continue
        words.add(stemmed)
    return words


def _same_value_fact(a: dict, b: dict, *, entities: Optional[Iterable[str]] = None) -> bool:
    """True when two claims share a concrete date or figure and topic words.

    The values must share at least one number, or two key tokens (so "October
    12" and "October 13" never merge on the month alone), and the claims must
    share topic words, so two unrelated claims quoting the same date stay apart.
    """
    entity_set = _story_entities(entities)
    # "5090" in "RTX 5090" names the product, not a figure of the fact: two
    # headlines about the same card must not merge on its model number.
    entity_figures = _entity_figures(entity_set) if entity_set else set()
    a_value, b_value = str(a.get("value") or ""), str(b.get("value") or "")
    a_keys = _value_key_tokens(a_value) - entity_figures - _name_numbers(a_value)
    b_keys = _value_key_tokens(b_value) - entity_figures - _name_numbers(b_value)
    shared = a_keys & b_keys
    if not shared:
        return False
    if sum(1 for token in shared if token.isdigit()) < 1 and len(shared) < 2:
        return False
    if entity_set:
        a_topic = _content_words_no_entities(
            f"{a.get('claim', '')} {a.get('value', '')}", entity_set
        )
        b_topic = _content_words_no_entities(
            f"{b.get('claim', '')} {b.get('value', '')}", entity_set
        )
        ent_tokens = _entity_tokens(entity_set) | _entity_alias_tokens(entity_set)
        shared_topic = a_topic & b_topic
        if not shared_topic:
            return False
        if shared_topic and shared_topic.issubset(ent_tokens):
            return False
        return True
    return bool(_topic_words(str(a.get("claim") or "")) & _topic_words(str(b.get("claim") or "")))




def _value_figures(value: object) -> set[str]:
    """Digit figures in a value (thousands separators already dropped)."""
    return _value_key_tokens(str(value or "")) - _MONTHS


def _label_figures(claim: dict) -> set[str]:
    """Digit figures a claim's label (claim text) states."""
    return _value_key_tokens(str(claim.get("claim") or "")) - _MONTHS


def _year_like(token: str) -> bool:
    """True for a four-digit calendar-year figure (1000-2999)."""
    return len(token) == 4 and token.isdigit() and 1000 <= int(token) <= 2999


def _claim_text_hard_tokens(claim: dict) -> tuple[set[str], set[str]]:
    """The figures and month names a claim's label (claim text) states."""
    tokens = _value_key_tokens(str(claim.get("claim") or ""))
    return {token for token in tokens if token not in _MONTHS}, tokens & _MONTHS


def _values_hard_conflict(a: dict, b: dict) -> bool:
    """True when two claims' values state contradicting figures or dates.

    The subject's own number (a figure the label also states, such as the "4"
    in "Modern Warfare 4") and four-digit calendar years are not facts the
    values disagree about, so they never force a conflict. A figure or month
    only one side's value states is no conflict either (the other value simply
    states less): two claims conflict only when both values carry a figure
    (or a month) the other does not share, so "October 16" and "October 23"
    are different facts while "13th to 20th October" and "October 13" are not.
    """
    a_label = _label_figures(a)
    b_label = _label_figures(b)
    a_figures = {
        token for token in _value_figures(a.get("value"))
        if token not in a_label and not _year_like(token)
    }
    b_figures = {
        token for token in _value_figures(b.get("value"))
        if token not in b_label and not _year_like(token)
    }
    if a_figures and b_figures and not _figures_agree(a_figures, b_figures):
        return True
    a_months = _value_key_tokens(str(a.get("value") or "")) & _MONTHS
    b_months = _value_key_tokens(str(b.get("value") or "")) & _MONTHS
    if a_months and b_months and not (a_months & b_months):
        return True
    return False


def _labels_differ_in_date_or_number(a: dict, b: dict) -> bool:
    """True when the two labels state different figures or month names.

    A claim's label carries its own fact, so two labels that name a different
    number or month ("...early access on October 16" against "...release on
    October 23") describe different facts even when the values happen to
    overlap. A label with no figure or month states neither, so it never
    differs from the other on its own.
    """
    a_numbers, a_months = _claim_text_hard_tokens(a)
    b_numbers, b_months = _claim_text_hard_tokens(b)
    return bool((a_numbers ^ b_numbers) or (a_months ^ b_months))


def _claim_entities(claim: dict, entities: Optional[Iterable[str]]) -> set[str]:
    """The story's primary entities a claim's text or value names.

    ``entities`` is the story's canonical entity list (the "primary entities"),
    and each one the claim names is returned. The check needs that list: a
    claim's own proper-name phrases are not a reliable primary-entity list for
    claims (a lowercase or sentence-leading subject yields none), so without it
    the entity condition is skipped rather than guessed.
    """
    if not entities:
        return set()
    text = f"{claim.get('claim', '')} {claim.get('value', '')}"
    return {entity for entity in entities if _claim_names_entity(text, entity)}


def _claims_share_entity(
    a: dict, b: dict, entities: Optional[Iterable[str]]
) -> bool:
    """True when two claims share a primary entity (or no list is given).

    A claim that names none of the story's primary entities cannot be shown to
    be about the same subject as another, so it is not blocked here; the other
    merge conditions still apply.
    """
    a_entities = _claim_entities(a, entities)
    b_entities = _claim_entities(b, entities)
    if not a_entities or not b_entities:
        return True
    return bool(a_entities & b_entities)


def _same_fact(
    a: dict, b: dict, *, entities: Optional[Iterable[str]] = None
) -> bool:
    """True when two claims describe one fact and may merge into one.

    They may merge only when every condition holds: (a) they come from
    different sources (two claims from one source never merge -- one article is
    never two versions of its own fact); (b) their values state no contradicting
    figure, date or month; (c) they share a primary entity and their content
    words overlap under the existing measure (same normalized claim text, or a
    shared date/figure plus topic words); and (d) their labels state the same
    figures and months, so a label that names a different date or number is a
    different fact.
    """
    if _source_url_key(a.get("source_url")) == _source_url_key(b.get("source_url")):
        return False
    if _values_hard_conflict(a, b):
        return False
    if _labels_differ_in_date_or_number(a, b):
        return False
    if not _claims_share_entity(a, b, entities):
        return False
    if _claim_key(a) == _claim_key(b):
        return True
    return _same_value_fact(a, b, entities=entities)



def _claim_groups(
    claims: list[dict], *, entities: Optional[Iterable[str]] = None
) -> list[list[dict]]:
    """Group claims that describe one fact.

    Claims group when :func:`_same_fact` holds: different sources, values whose
    figures/dates do not contradict, a shared primary entity with overlapping
    content words, and labels that agree on their figures and months. Each
    group holds at most one claim per source, so a fact's versions always come
    from distinct sources: "The test runs from 13th to 20th October" and
    "October 13" are the same fact, while a different date ("October 12") or a
    second claim from the same source stays its own fact.
    """
    groups: list[list[dict]] = []
    for claim in claims or []:
        claim_source = _source_url_key(claim.get("source_url"))
        for group in groups:
            if any(
                _same_fact(claim, other, entities=entities) for other in group
            ) and all(
                _source_url_key(other.get("source_url")) != claim_source
                for other in group
            ):
                group.append(claim)
                break
        else:
            groups.append([claim])
    return groups



def _hedge_count(value: str) -> int:
    text = str(value or "").lower()
    count = 0
    for word in _merge_hedge_words():
        if word and word in text:
            count += 1
    return count


def _find_hedge(text: object, words: tuple[str, ...]) -> str:
    """The first hedge word or phrase in ``text`` as a whole word, or "".

    Whole-word matching keeps "disappears to" from counting as "appears to".
    """
    lowered = str(text or "").lower()
    for word in words:
        if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", lowered):
            return word
    return ""


#: Claim kinds a dropped hedge demotes. A statement keeps its speaker's words
#: and an opinion is already hedged by its kind.
RUMOR_DEMOTABLE_KINDS = frozenset({"confirmed", "reported"})


def apply_rumor_hedge(claim: dict) -> dict:
    """Demote a claim to rumor when its quote is hedged but its value is not.

    The source wrote "The RTX 5090 also seemingly vanished from NVIDIA's own
    marketplace" and the extracted value said "vanished": the hedge was lost,
    so the claim is no longer the source's assertion. It becomes kind
    ``rumor`` with ``hedge_lost`` naming the word, which keeps it out of
    confirmation and sends the writer to the unconfirmed section.
    """
    kind = str(claim.get("kind") or "").strip().lower()
    if kind not in RUMOR_DEMOTABLE_KINDS:
        return claim
    words = _rumor_hedge_words()
    if _find_hedge(claim.get("value"), words):
        return claim
    # The hedge must govern the part of the quote the value came from: in
    # "The announcement is expected next month, and retailers have reportedly
    # begun listings" the hedge belongs to the retailers, not the announcement.
    clause = _clause_for_value(str(claim.get("quote") or ""), str(claim.get("value") or ""))
    hedge = _find_hedge(_hedge_scope(clause, str(claim.get("value") or "")), words)
    if not hedge:
        return claim
    return {**claim, "kind": "rumor", "hedge_lost": hedge}


#: An appositive that names what an organization is ("MachineGames, developers
#: of Wolfenstein", "id Software, the studio behind Doom") describes the
#: organization, so a hedge on the clause's verb does not reach it.
_APPOSITIVE_SPLIT_RE = re.compile(
    r",\s+(?=(?:the\s+|a\s+|an\s+)?(?:[\w-]+\s+){0,2}?"
    r"(?:developers?|makers?|creators?|publishers?|studios?|teams?|owners?)\s+(?:of|behind)\b)",
    re.IGNORECASE,
)


def _hedge_scope(clause: str, value: str) -> str:
    """The part of ``clause`` a hedge must sit in to govern ``value``.

    "id Software has apparently deepened its ties with MachineGames, developers
    of Wolfenstein" holds two facts: the hedged one (the ties) and an
    appositive (who made Wolfenstein). A value drawn from the appositive is
    judged on the appositive alone. Every segment that ties for the best word
    overlap is kept, so a value that could come from the hedged part stays
    hedged.
    """
    segments = [part.strip() for part in _APPOSITIVE_SPLIT_RE.split(clause) if part.strip()]
    if len(segments) <= 1:
        return clause
    value_words = _clause_words(value)
    scored = [(len(_clause_words(segment) & value_words), segment) for segment in segments]
    best = max(score for score, _ in scored)
    return " ".join(segment for score, segment in scored if score == best)


#: Words that say a claim is a rumor. "Leak" is left out on purpose: "Valve
#: sues a leaker" is a fact about a lawsuit, and leak stories are the topic
#: filter's business.
_RUMOR_LABEL_RE = re.compile(
    r"\b(?:rumou?rs?|rumou?red|speculation|speculated)\b", re.IGNORECASE
)
#: Words that make a claim a response to a rumor rather than the rumor itself:
#: a denial, a dismissal, a confirmation, a "not true".
_RUMOR_RESPONSE_RE = re.compile(
    r"\b(?:den(?:y|ies|ied|ial|ials)|dismiss(?:es|ed)?|debunk(?:s|ed)?|"
    r"refut(?:e|es|ed)|reject(?:s|ed)?|respond(?:s|ed)?|responses?|"
    r"address(?:es|ed)?|quash(?:es|ed)?|shoots? down|shot down|"
    r"false|untrue|not true|isn'?t true|aren'?t true|not accurate|inaccurate|"
    r"confirm(?:s|ed)?|clarif(?:y|ies|ied))\b",
    re.IGNORECASE,
)


def apply_rumor_label(claim: dict) -> dict:
    """Demote a claim to rumor when it describes a rumor rather than answering one.

    "GeForce RTX 5090 discontinuation rumors" with the value "GeForce RTX 5090
    is being discontinued" is the rumor's own content stored as a report: a
    writer sentence stating it would pass verification as supported. When a
    reportable claim's label or value calls it a rumor or speculation and says
    nothing that answers the rumor ("denied", "not true", "confirms"), it
    becomes kind ``rumor`` and records why in ``kind_changed``. "Jeff Fisher
    denied discontinuation rumors" and "Nintendo confirms the price rumors"
    stay as they are.
    """
    kind = str(claim.get("kind") or "").strip().lower()
    if kind not in RUMOR_DEMOTABLE_KINDS:
        return claim
    text = f"{claim.get('claim') or ''} {claim.get('value') or ''}"
    if not _RUMOR_LABEL_RE.search(text) or _RUMOR_RESPONSE_RE.search(text):
        return claim
    return {**claim, "kind": "rumor", "kind_changed": f"{kind}->rumor (the claim describes a rumor)"}


#: Distinctive content words a confirmed claim must share with a demoted rumor
#: before the rumor is restored to a report.
RUMOR_RESTORE_OVERLAP = 2


def _rumor_words(text: str, excluded: set[str]) -> set[str]:
    """Stemmed content words of ``text`` without stop words, numbers or entities."""
    return _topic_words(text) - excluded


def restore_confirmed_rumors(
    claims: list[dict], *, entities: Optional[Iterable[str]] = None
) -> tuple[list[dict], int]:
    """Restore a demoted rumor to ``reported`` when the event it doubts is confirmed.

    "Fans had been speculating that the game would be delayed" is a true report
    once the sheet also carries a confirmed "Delayed until 2027": the speculation
    happened, and its subject is not in doubt. A demoted rumor whose distinctive
    content words (entity and product names excluded) overlap a confirmed or
    statement claim by at least :data:`RUMOR_RESTORE_OVERLAP` is restored. A rumor
    about something unrelated stays a rumor.
    """
    excluded: set[str] = set()
    for entity in entities or ():
        excluded.update(_stem(token) for token in _word_tokens(entity))
    confirmed = [
        _rumor_words(
            f"{claim.get('claim') or ''} {claim.get('value') or ''}", excluded
        )
        for claim in claims or []
        if str(claim.get("kind") or "").lower() in ("confirmed", "statement")
    ]
    restored: list[dict] = []
    count = 0
    for claim in claims or []:
        if str(claim.get("kind") or "").lower() != "rumor":
            restored.append(claim)
            continue
        words = _rumor_words(
            f"{claim.get('claim') or ''} {claim.get('value') or ''}", excluded
        )
        if any(len(words & other) >= RUMOR_RESTORE_OVERLAP for other in confirmed):
            restored.append({
                **claim,
                "kind": "reported",
                "kind_restored": "rumor->reported (the speculated event is confirmed)",
            })
            count += 1
        else:
            restored.append(claim)
    return restored, count


#: Where a quote splits into separately asserted clauses: sentence ends,
#: semicolons, dashes, and a comma before a coordinating or relative word.
_CLAUSE_SPLIT_RE = re.compile(
    r"(?<=[.!?])\s+|;\s+|\s+[\u2014\u2013-]\s+"
    r"|,\s+(?=(?:and|but|while|although|though|whereas|which|whilst)\b)",
    re.IGNORECASE,
)


def _clause_words(text: str) -> set[str]:
    return {
        _stem(token)
        for token in _word_tokens(cluster.strip_diacritics(text))
        if token not in _STOP_WORDS and not token.isdigit()
    }


def _clause_for_value(quote: str, value: str) -> str:
    """The clause of ``quote`` that shares the most content words with ``value``.

    Falls back to the whole quote when no clause shares a word, so a value the
    clauses cannot place is judged on everything it cited.
    """
    clauses = [part.strip() for part in _CLAUSE_SPLIT_RE.split(quote) if part and part.strip()]
    if len(clauses) <= 1:
        return quote
    value_words = _clause_words(value)
    scored = [(len(_clause_words(clause) & value_words), clause) for clause in clauses]
    best_score = max(score for score, _ in scored)
    if best_score == 0:
        return quote
    return next(clause for score, clause in scored if score == best_score)


def _merge_score(claim: dict) -> tuple[int, int, int]:
    """Pick the value that keeps the story honest: most hedged, then weakest kind.

    A fact whose sources disagree (one wrote "estimated", another wrote a bare
    figure) must keep the hedged value, and the weakest kind, so an estimate is
    never flattened into a confirmation and a plan stated as a possibility is
    never upgraded to a fact.
    """
    return (-_hedge_count(str(claim.get("value", ""))), KIND_STRENGTH.get(claim["kind"], 0), -len(str(claim.get("value", ""))))


def _merge_origins(group: list[dict]) -> str:
    """One or more named origins, or 'unstated' when none is named."""
    named = sorted({claim["origin"] for claim in group if claim["origin"] != UNSTATED_ORIGIN})
    return "; ".join(named) if named else UNSTATED_ORIGIN


def _merge_affiliations(group: list[dict]) -> str:
    """One or more named affiliations, or '' when none is named."""
    named = sorted({
        str(claim.get("affiliation") or "").strip()
        for claim in group
        if str(claim.get("affiliation") or "").strip()
    })
    return "; ".join(named)


def _merge_group(group: list[dict], *, prefer_url: str | None = None) -> dict:
    """Collapse the claims of one fact (same fact) into one.

    ``prefer_url`` names the source whose wording should represent the merged
    fact: the central claim takes the tier-1 source's own value (so the source
    that confirms it is the source that wrote it), while the other sources'
    versions are kept as corroboration.
    """
    candidates = group
    if prefer_url is not None:
        preferred = [
            claim for claim in group
            if _source_url_key(claim.get("source_url")) == prefer_url
        ]
        if preferred:
            candidates = preferred
    best = min(candidates, key=_merge_score)
    merged = {
        "claim": str(best["claim"]),
        "value": str(best["value"]),
        "source_urls": sorted({claim["source_url"] for claim in group}),
        "origin": _merge_origins(group),
        "affiliation": _merge_affiliations(group),
        "confidence": min(float(claim["confidence"]) for claim in group),
        "kind": min((claim["kind"] for claim in group), key=KIND_STRENGTH.get),
        # Each source's own wording, so confirmation can require that a
        # confirming source actually states the merged value's specifics and a
        # tier-1 source never backs words only another source used.
        "versions": [
            {"source_url": claim["source_url"], "value": str(claim["value"])}
            for claim in group
        ],
        # The evidence verdict of each source behind this fact (quote and
        # attribution checked verbatim, speaker grounded, not anonymous/self/
        # product). Diagnostics only: confirmation does not read it yet.
        "evidence": _merge_evidence(group),
    }
    # Diagnostics recorded on a member (a statement demoted for lack of a
    # speaker, a hedge the value dropped) survive the merge.
    for note in ("kind_changed", "hedge_lost"):
        values = sorted({str(claim[note]) for claim in group if claim.get(note)})
        if values:
            merged[note] = "; ".join(values)
    trims = [item["value_trimmed"] for item in group if isinstance(item.get("value_trimmed"), dict)]
    if trims:
        # Keep the record of any clause dropped from a member's value.
        merged["value_trimmed"] = trims
    return merged


def _value_specifics(value: object) -> set[str]:
    """The concrete bits of a value: its figures and absolute qualifiers."""
    specifics = _numbers_in(value)
    for qualifier in _ABSOLUTE_QUALIFIERS:
        if _word_in(value, qualifier):
            specifics.add(qualifier)
    return specifics


def _version_supports(merged: dict, version_value: object) -> bool:
    """True when a source's own value carries every specific the merged value has.

    A merged fact (for example "full Year 1 DLC roster") must not be confirmed by
    a source whose own value omits a specific word ("Year 1 DLC roster"): the
    tier-1 source would be backing words it never wrote.
    """
    specifics = _value_specifics(merged.get("value"))
    if not specifics:
        return True
    return specifics <= _value_specifics(version_value)


def _source_supports(merged: dict, url_key: str) -> bool:
    """True when one source's own value backs the merged fact.

    A tier-1 source confirms only as long as one of its claims carries every
    specific of the merged value: it never confirms wording that only another
    source stated. When the source stated the fact more than once (for example
    splitting a date into its own claim), any of its versions may support it.
    """
    versions = [
        version for version in merged.get("versions") or []
        if _source_url_key(version.get("source_url")) == url_key
    ]
    return bool(versions) and any(
        _version_supports(merged, version.get("value")) for version in versions
    )


def merge_claims(
    claims: list[dict], *, entities: Optional[Iterable[str]] = None
) -> list[dict]:
    """Merge duplicate claims across sources: one claim per fact.

    A fact groups every claim that describes it (:func:`_claim_groups`) -- from
    different sources, with no contradicting figures or dates, sharing a primary
    entity and overlapping content words, and with labels that agree on their
    dates and numbers -- and is stored once, listing every source URL that
    states it (``source_urls``), taking the weakest ``kind`` when sources
    disagree, keeping the hedge words in the value, joining the named origins,
    and keeping the lowest confidence. ``entities`` is the story's primary
    entity list, used to check that the merged claims share a subject.
    """
    merged = [_merge_group(group) for group in _claim_groups(claims, entities=entities)]
    return _resolve_version_conflicts(merged)


def _keep_sources(claim: dict, urls: set[str], value: str) -> dict:
    """A copy of ``claim`` that only the sources in ``urls`` back, worded as ``value``."""
    keep = lambda url: _source_url_key(url) in urls  # noqa: E731
    return {
        **claim,
        "value": value,
        "source_urls": [url for url in claim.get("source_urls") or [] if keep(url)],
        "versions": [v for v in claim.get("versions") or [] if keep(v.get("source_url"))],
        "evidence": [e for e in claim.get("evidence") or [] if keep(e.get("source_url"))],
    }


def _resolve_version_conflicts(claims: list[dict]) -> list[dict]:
    """Settle sources that disagree on a figure or date inside one merged claim.

    Two claims merge when they share *some* figure ("from Nov 4 until Jan 28" and
    "from Nov 4 until Jan 29" share "Nov 4"), so a merged claim can hold versions
    that contradict each other, worded by whichever source scored best. Two
    versions contradict when each states a figure the other lacks (extra detail
    in one is not a contradiction). The version that most others contradict is
    dropped from the claim, with its source, until none contradict. A tie is
    broken by how many sources in the other claims state the figures one version
    has and the other lacks. When that is tied too nothing is guessed: each
    remaining version becomes its own claim, worded and sourced as that source
    wrote it.
    """
    resolved: list[dict] = []
    for claim in claims:
        versions = [v for v in claim.get("versions") or [] if isinstance(v, dict)]
        tokens = [_figure_and_month_tokens(v.get("value")) - _MONTHS for v in versions]
        alive = list(range(len(versions)))

        def clash(i: int, j: int) -> bool:
            return bool(tokens[i] - tokens[j]) and bool(tokens[j] - tokens[i])

        def backers(i: int, rivals: list[int]) -> int:
            contested = set().union(*(tokens[i] - tokens[j] for j in rivals)) if rivals else set()
            return len({
                _source_url_key(v.get("source_url"))
                for other in claims if other is not claim
                for v in other.get("versions") or []
                if contested and contested <= _figure_and_month_tokens(v.get("value"))
            })

        split = False
        while len(alive) > 1:
            counts = {i: [j for j in alive if j != i and clash(i, j)] for i in alive}
            worst = max(len(rivals) for rivals in counts.values())
            if worst == 0:
                break
            top = [i for i in alive if len(counts[i]) == worst]
            if len(top) > 1:
                support = {i: backers(i, counts[i]) for i in top}
                top = [i for i in top if support[i] == min(support.values())]
                if len(top) > 1:
                    split = True
                    break
            alive.remove(top[0])
        if split:
            resolved += [
                _keep_sources(claim, {_source_url_key(versions[i].get("source_url"))}, str(versions[i].get("value")))
                for i in alive
            ]
        elif len(alive) == len(versions):
            resolved.append(claim)
        else:
            urls = {_source_url_key(versions[i].get("source_url")) for i in alive}
            resolved.append(_keep_sources(claim, urls, str(versions[min(alive)].get("value"))))
    return resolved


def _collapse_contained_origins(names: set[str]) -> list[str]:
    """Drop any origin whose match key contains another origin's from the set.

    "alinea analytics ltd" contains "alinea analytics", so only the shorter,
    more general name is kept; two spellings of one origin thus count once. A
    known organization (from ``data/orgs.json``) is never dropped in favour of a
    shorter form that is not itself a known organization, or that is only its
    alias, so "embark studios" wins over "embark".
    """
    organizations = load_organizations()
    ordered = sorted(names, key=lambda name: (len(name.split()), len(name), name))
    kept: list[str] = []
    for name in ordered:
        key = _origin_key(name)
        replaced = False
        for index, other in enumerate(kept):
            if not _contains_name(key, _origin_key(other)):
                continue
            other_key = _origin_key(other)
            # A canonical organization wins over a shorter form that is not one, or that
            # is only its alias ("embark" -> "embark studios").
            if key in organizations and (
                other_key not in organizations or load_organization_aliases().get(other_key) == key
            ):
                kept[index] = name
            replaced = True
            break
        if not replaced:
            kept.append(name)
    return sorted(kept)


def _collapse_origin_identities(names: set[str]) -> dict[str, str]:
    """Map every canonical name to the single identity it collapses to.

    Applies the same containment rule as :func:`_collapse_contained_origins` --
    two spellings of one name where one is a whole-word part of the other count
    once, and a known organization (``data/orgs.json``) is never dropped in
    favour of a shorter form that is not itself a known organization -- but
    returns the full mapping instead of a list, so a caller can group counts by
    the representative. A name with no counterpart maps to itself.
    """
    organizations = load_organizations()
    ordered = sorted(names, key=lambda name: (len(name.split()), len(name), name))
    kept: list[str] = []
    for name in ordered:
        key = _origin_key(name)
        replaced = False
        for index, other in enumerate(kept):
            if not _contains_name(key, _origin_key(other)):
                continue
            other_key = _origin_key(other)
            # A canonical organization wins over a shorter form that is not one, or that
            # is only its alias ("embark" -> "embark studios").
            if key in organizations and (
                other_key not in organizations or load_organization_aliases().get(other_key) == key
            ):
                kept[index] = name
            replaced = True
            break
        if not replaced:
            kept.append(name)
    identities: dict[str, str] = {}
    for name in names:
        key = _origin_key(name)
        representative = name
        for candidate in kept:
            candidate_key = _origin_key(candidate)
            if (
                candidate_key == key
                or _contains_name(key, candidate_key)
                or _contains_name(candidate_key, key)
            ):
                representative = candidate
                break
        identities[name] = representative
    return identities


def _claim_source_url_key(claim: dict) -> str:
    """Match key for the source that states a claim.

    Kept claims carry a single ``source_url``; merged claims carry
    ``source_urls``. Either form must resolve to the same gathered source.
    """
    urls = claim.get("source_urls")
    if isinstance(urls, list) and urls:
        return _source_url_key(next((url for url in urls if url), None))
    return _source_url_key(claim.get("source_url"))


def _confirmation_origins(
    claims: list[dict],
    by_url: dict[str, dict],
    *,
    aliases: dict[str, str] | None = None,
    corroborating: list[dict] | None = None,
) -> list[str]:
    """Distinct attributed origins among the claims, tier- and kind-filtered.

    An origin counts only when its claim is of a confirming kind
    (:data:`CONFIRMING_KINDS`) and its source is not tier-3; a rumor, an opinion
    or a statement never counts toward confirmation. Each origin is canonicalized
    (case, possessives, titles, aliases). A claim whose ``affiliation`` names the
    organization a person speaks for counts as that organization, so an executive
    producer and the studio they work for are one origin. One article never
    counts as two independent origins: whatever canonicals a single source
    states, it contributes a single name (the longest of them), and when one
    canonical origin is contained in another they are treated as one, keeping the
    shorter name. ``corroborating`` names other sources' claims that corroborate
    the central fact; they count as those sources stating it, each using its own
    origin, subject to the same tier and kind filters.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    per_source: dict[str, set[str]] = {}
    for claim in [*(claims or []), *(corroborating or [])]:
        if claim.get("absence") or is_absence_claim(claim):
            continue
        if claim.get("kind") not in CONFIRMING_KINDS:
            continue
        source = by_url.get(_claim_source_url_key(claim))
        if source is None or source.get("tier") == 3:
            continue
        bucket = per_source.setdefault(_source_url_key(source.get("link")), set())
        affiliation = str(claim.get("affiliation") or "").strip().lower()
        if affiliation and affiliation != UNSTATED_ORIGIN:
            canonical = canonicalize_origin(affiliation, aliases)
            if canonical and canonical != UNSTATED_ORIGIN and not _is_anonymous_origin(canonical, aliases):
                bucket.add(canonical)
                continue
        for token in str(claim.get("origin") or "").split(";"):
            canonical = canonicalize_origin(token, aliases)
            if canonical and canonical != UNSTATED_ORIGIN and not _is_anonymous_origin(canonical, aliases):
                bucket.add(canonical)
    names = {max(bucket, key=len) for bucket in per_source.values() if bucket}
    return _collapse_contained_origins(names)


def confirmation_from_sources(
    sources: list[dict],
    *,
    claims: list[dict] | None = None,
    merged: dict | None = None,
    allow_single_origin_attributed: bool = False,
    aliases: dict[str, str] | None = None,
    entities: list[str] | None = None,
    corroborating: list[dict] | None = None,
) -> dict:
    """Assess the confirmation rule against the cluster's sources and claims.

    Confirmed when at least one tier-1 source states a passed claim, OR the
    passed claims carry at least two independent attributed origins (outlets
    repeating the same origin count as one, and two origins from the same single
    article never count as two), OR the headline claim is an organization's own
    announcement independently attributed by enough sources (the "first-party"
    rule; see :func:`_first_party_origins`). Origins are canonicalized through
    ``aliases`` (:func:`load_origin_aliases`), so different spellings of one name
    collapse, and only claims of kind confirmed/reported/estimate count: a rumor,
    an opinion or a statement never confirms. When ``allow_single_origin_attributed``
    is set, a single attributed (named, non-"unstated") origin also confirms.
    Tier 3 never counts. ``claims`` are the pre-merge claims of the story's
    central fact (``source_url`` singular, or ``source_urls`` on merged claims);
    confirmation is about who produced that claim, so the origins of any other
    claim never count.

    ``merged`` is the merged central claim: when given, a tier-1 source counts
    only if its own value carries every specific of the merged value, so a tier-1
    source never confirms wording that only another source stated.

    ``corroborating`` names other sources' claims that corroborate the central
    fact: they count toward the two-origins rule and the first-party rule, each
    using its own origin and kind, but never toward the tier-1 or tier-3 counts.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    by_url = _sources_by_url(sources)
    origins = _confirmation_origins(
        claims, by_url, aliases=aliases, corroborating=corroborating
    )
    if claims is not None:
        claim_urls = {_claim_source_url_key(claim) for claim in claims}
        tier1 = 0
        for source in sources:
            if source["tier"] != 1 or _source_url_key(source.get("link")) not in claim_urls:
                continue
            if merged is not None and not _source_supports(merged, _source_url_key(source.get("link"))):
                continue
            tier1 += 1
        tier3 = sum(
            1 for source in sources
            if source["tier"] == 3 and _source_url_key(source.get("link")) in claim_urls
        )
        first_party_orgs, _source_org, first_party_owners = _first_party_origins(
            claims, by_url, aliases, entities, corroborating=corroborating
        )
    else:
        tier1 = sum(1 for source in sources if source["tier"] == 1)
        tier3 = sum(1 for source in sources if source["tier"] == 3)
        first_party_orgs, first_party_owners = [], set()
    single_origin_attributed = len(origins) == 1
    first_party = (
        claims is not None and len(first_party_owners) >= _min_first_party_sources()
    )
    if merged is not None and str(merged.get("kind") or "") == "opinion":
        # A candidate whose central fact is a judgement is never confirmable:
        # an opinion can be repeated by every outlet and still be no fact.
        confirmed, rule, reason = False, "unconfirmed", "the central claim is an opinion"
    elif tier1 >= 1:
        confirmed, rule = True, "tier1"
        reason = "a tier-1 source states the headline claim"
    elif len(origins) >= 2:
        confirmed, rule = True, "two-independent-origins"
        reason = "two independent named origins support the headline claim"
    elif first_party:
        confirmed, rule = True, "first-party"
        organization = ", ".join(first_party_orgs) or "an organization"
        reason = (
            f"{len(first_party_owners)} independent sources attribute the "
            f"headline claim to {organization}"
        )
    elif allow_single_origin_attributed and single_origin_attributed:
        confirmed, rule = True, "single-origin-attributed"
        reason = (
            "a single attributed origin supports the headline claim and "
            "single-origin confirmation is enabled"
        )
    else:
        confirmed, rule = False, "unconfirmed"
        reason = "no tier-1 source and fewer than two independent named origins"
    return {
        "tier1_sources": tier1,
        "tier3_sources": tier3,
        "origins": origins,
        "first_party_organizations": first_party_orgs,
        "first_party_sources": len(first_party_owners),
        "single_origin_attributed": single_origin_attributed,
        "rule": rule,
        "confirmed": confirmed,
        "reason": reason,
    }


# --- the central claim -------------------------------------------------------


def _title_overlap_score(claim: dict, title_tokens: set[str]) -> int:
    """How many headline words the claim's text and value restate."""
    text = f"{str(claim.get('claim', ''))} {str(claim.get('value', ''))}"
    return len(title_tokens & _word_tokens(text))


#: A tier-1 source only sets the central claim when its own claim restates at
#: least this fraction of the seed headline's significant tokens. Overridable
#: through ``facts.min_central_overlap`` in config.yaml.
DEFAULT_MIN_CENTRAL_OVERLAP = 0.5


def _min_central_overlap() -> float:
    """The configured headline-overlap threshold for a tier-1 central claim."""
    config = load_config().get("facts") or {}
    try:
        value = float(config.get("min_central_overlap", DEFAULT_MIN_CENTRAL_OVERLAP))
    except (TypeError, ValueError):
        value = DEFAULT_MIN_CENTRAL_OVERLAP
    return min(max(value, 0.0), 1.0)


def _headline_significant_units(title: str, canonical: list[str]) -> list[tuple[str, str]]:
    """The headline's significant tokens: each entity, month and number once.

    "Significant token" means an entity, a date or a number, not each word of a
    long headline: a compound headline ("... but Xbox Game Pass ...") is not
    failed just because a claim about its main fact omits the other clause. A
    stop entity such as "Year 1 DLC" is no entity, but its bare number still
    counts here.
    """
    units: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str) -> None:
        key = (kind, value)
        if value and key not in seen:
            seen.add(key)
            units.append(key)

    for entity in canonical or []:
        add("entity", entity)
    for month in re.findall(r"[a-z]+", cluster.strip_diacritics(title).lower()):
        if month in _MONTHS:
            add("token", month)
    for token in _title_key_tokens(title):
        if token not in _MONTHS:
            add("token", token)
    return units


def _claim_names_entity(text: str, entity: str) -> bool:
    """True when the claim's text names the entity or any of its aliases."""
    if cluster.contains_entity(text, entity):
        return True
    return any(cluster.contains_entity(text, alias) for alias in entity_aliases(entity))


def _claim_overlap_fraction(claim: dict, units: list[tuple[str, str]]) -> float:
    """The share of the headline's significant units the claim restates."""
    if not units:
        return 1.0
    text = f"{str(claim.get('claim', ''))} {str(claim.get('value', ''))}"
    tokens = _word_tokens(cluster.strip_diacritics(text))
    shared = 0
    for kind, value in units:
        if kind == "token":
            shared += value in tokens
        else:
            shared += _claim_names_entity(text, value)
    return shared / len(units)


#: Headline words that state the headline's own action. The fallback in
#: ``_headline_restated`` uses them when the headline is nothing but the story's
#: entities, so a claim that names the entity still has to state what it does.
_HEADLINE_VERB_TOKENS = frozenset({
    "is", "are", "was", "were", "am", "be", "been", "being",
    "says", "said", "say", "will", "would", "does", "do", "did",
    "announces", "announced", "announce",
    "reveals", "revealed", "reveal",
    "confirms", "confirmed", "confirm",
    "launches", "launched", "launch",
    "adds", "added", "add",
    "gets", "got", "has", "have", "had",
})


_YEAR_TOKEN_RE = re.compile(r"(?:19|20)\d\d")


def _names_most_of(text: str, entity: str) -> bool:
    """True when ``text`` names the entity, or at least two of its words.

    A title-cased headline can turn into one long "entity" ("PBA Pro Bowling 2027 Rolls Onto Xbox") that no claim
    repeats whole. Years and short words do not count, so "Steam Machine" does not name "Steam Deck".
    """
    if _claim_names_entity(text, entity):
        return True
    words = {word for word in _word_tokens(cluster.strip_diacritics(entity)) if len(word) > 2 and not word.isdigit()}
    return len(words & _word_tokens(cluster.strip_diacritics(text))) >= 2


def _headline_restated(
    claim: dict,
    *,
    title: str,
    units: list[tuple[str, str]],
    threshold: float,
    source_title: str = "",
) -> bool:
    """Whether a claim restates enough of the headline to be its central claim.

    The story's canonical entities are set aside: a claim that only names the
    company or the game must never clear ``facts.min_central_overlap``. What the
    measure counts is the headline's *claim-specific* content -- its figures and
    dates (the significant units that are not entities); a bare year counts only
    when the headline has no other, and the claim or
    its page's own title (``source_title``) must name a story entity. When the headline has
    none (it is only entities and stop words), the old significant-unit measure
    applies, but only when the claim also states one of the headline's numbers,
    dates or verbs.
    """
    claim_specific = [(kind, value) for kind, value in units if kind != "entity"]
    # A year is no figure of its own: Steam's "Weekly Top Sellers ... 2026" page once confirmed "Steam Deck
    # sales estimated to have fallen by 76% in 2026" on the shared "2026" alone (2026-12-29).
    claim_specific = [unit for unit in claim_specific if not _YEAR_TOKEN_RE.fullmatch(unit[1])] or claim_specific
    if claim_specific:
        entities = [value for kind, value in units if kind == "entity"]
        text = f"{str(claim.get('claim', ''))} {str(claim.get('value', ''))} {source_title}"
        if entities and not any(_names_most_of(text, entity) for entity in entities):
            return False
        return _claim_overlap_fraction(claim, claim_specific) >= threshold
    if _claim_overlap_fraction(claim, units) < threshold:
        return False
    hard = _title_key_tokens(title)
    verbs = _word_tokens(cluster.strip_diacritics(title)) & _HEADLINE_VERB_TOKENS
    if not hard and not verbs:
        return False
    text = f"{str(claim.get('claim', ''))} {str(claim.get('value', ''))}"
    claim_words = _word_tokens(cluster.strip_diacritics(text))
    return bool(claim_words & (hard | verbs))


#: Words that mark a clause as something its speaker said.
_ATTRIBUTION_CUE_RE = re.compile(
    r"\b(?:according to|says|said|say|states|stated|told|tells|denies|denied|deny|"
    r"confirms|confirmed|announces|announced|claims|claimed|insists|insisted|"
    r"adds|added|notes|noted)\b",
    re.IGNORECASE,
)
#: "A, but B" in a claim value: a comma, semicolon or dash before "but", or a space.
_BUT_SPLIT_RE = re.compile(r"(?:\s*[,;\u2014\u2013]\s*|\s+-\s+|\s+)but\s+", re.IGNORECASE)


def _names_in(text: str, names: set[str]) -> bool:
    keys = f" {cluster.normalize_title(cluster.strip_diacritics(str(text).lower()))} "
    return any(name and f" {name} " in keys for name in names)


def trim_unattributed_clause(claim: dict, *, aliases: dict[str, str]) -> Optional[str]:
    """Keep only the clause a verified speaker said; return the dropped clause.

    A headline such as "RTX 5090 not dead, says Nvidia -- but it's vanished
    from the marketplace" joins the speaker's statement and the outlet's own
    observation, and the extractor may copy both into one claim credited to
    Nvidia. Nvidia never said the second half. When a ``confirmed`` or
    ``statement`` claim's value is "A, but B" and exactly one half names its
    verified speaker together with an attribution cue ("according to Nvidia",
    "Fisher says"), while the other half names neither, the value keeps that
    half and the claim records the dropped one in ``value_trimmed``. A value in
    which no half names the speaker ("supply is tight, but we are doing all we
    can") is the speaker's own sentence and stays whole.
    """
    if str(claim.get("kind")) not in ("confirmed", "statement"):
        return None
    value = str(claim.get("value") or "")
    parts = _BUT_SPLIT_RE.split(value)
    if len(parts) != 2:
        return None
    # A raw claim carries one evidence dict; a merged claim carries a list.
    evidence = claim.get("evidence")
    entries = evidence if isinstance(evidence, list) else [evidence]
    names: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        speaker = str(entry.get("speaker") or "").strip()
        speaker_type = _normalize_speaker_type(entry.get("speaker_type"))
        if speaker and speaker_type in ("person", "organization"):
            names |= _evidence_speaker_names(
                speaker, aliases, speaker_type=speaker_type, sheet_speakers=None
            )
    if not names:
        return None
    named = [_names_in(part, names) for part in parts]
    attributed = [named[i] and bool(_ATTRIBUTION_CUE_RE.search(parts[i])) for i in range(2)]
    if attributed.count(True) != 1:
        return None
    keep = attributed.index(True)
    if named[1 - keep]:
        return None
    kept = parts[keep].strip().rstrip(",;:\u2014\u2013- ").strip()
    dropped = parts[1 - keep].strip()
    if not kept or not dropped:
        return None
    claim["value"] = kept
    claim["value_trimmed"] = {
        "dropped": dropped,
        "reason": "clause not attributed to the claim's speaker",
    }
    return dropped


#: A claim whose verified speaker the headline names ("... says Nvidia") may be
#: the central claim even when another claim shares more headline words, as long
#: as it still shares this fraction of the best claim's headline words (and at
#: least ``_MIN_SPEAKER_CENTRAL_TOKENS`` of them).
_SPEAKER_CENTRAL_FRACTION = 0.4
_MIN_SPEAKER_CENTRAL_TOKENS = 2


def _headline_names_verified_speaker(
    claim: dict, title_keys: str, aliases: dict[str, str]
) -> bool:
    """True when the headline names a person or organization whose statement is this claim.

    The speaker must have passed evidence verification for this very claim, and
    the claim must be something the speaker said (``confirmed`` or ``statement``).
    A person also matches through their company when the claim's own evidence
    names that company as their employer and the headline names the company.
    The headline "RTX 5090 not dead, says Nvidia ..." then names Nvidia, the
    claim "RTX 5090 is not dead, according to Nvidia" carries Nvidia's verified
    attribution, and an outlet's own observation about the same card does not.
    """
    if str(claim.get("kind")) not in ("confirmed", "statement"):
        return False
    for entry in claim.get("evidence") or []:
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        speaker = str(entry.get("speaker") or "").strip()
        speaker_type = _normalize_speaker_type(entry.get("speaker_type"))
        if not speaker or speaker_type not in ("person", "organization"):
            continue
        for name in _evidence_speaker_names(
            speaker, aliases, speaker_type=speaker_type, sheet_speakers=None
        ):
            if name and f" {name} " in title_keys:
                return True
        # "Creative Assembly exec pins the blame ..." names the company, not
        # the executive: a person whose own evidence names that company as
        # their employer (never a former one) speaks for it in the headline.
        affiliation = str(claim.get("affiliation") or "").strip()
        if (
            speaker_type == "person"
            and affiliation
            and _affiliation_stated_in_evidence(entry, affiliation, aliases)
        ):
            for name in _evidence_speaker_names(
                affiliation, aliases, speaker_type="organization", sheet_speakers=None
            ):
                if name and f" {name} " in title_keys:
                    return True
    return False


def central_claim(claims: list[dict], *, title: str = "") -> Optional[dict]:
    """Pick the claim that restates the cluster's seed headline.

    The cluster seed is its newest source; the seed headline becomes the cluster
    title, passed to ``facts()`` as ``title``. The central claim is the one
    whose text and value share the most words with that headline -- the claim
    the headline states is the claim this story must confirm. Among claims whose
    overlap is within 80% of the best, a confirmed claim with a named origin
    wins over a longer unstated statement; ties then break to the longer text.
    A headline that names its speaker ("... says Nvidia") is about what that
    speaker said: a ``confirmed`` or ``statement`` claim carrying that speaker's
    verified evidence is preferred even when an outlet's own observation (the
    other half of the headline) shares more of its words, provided it still
    shares enough of them. Otherwise a story whose headline reads "X, says Y,
    but Z" would be judged on Z, a single outlet's observation that no named
    speaker can confirm.

    Returns None when no headline is given or no extracted claim overlaps it.
    """
    title = str(title or "").strip()
    if not title:
        return None
    title_tokens = _word_tokens(title)
    title_keys = f" {cluster.normalize_title(cluster.strip_diacritics(title.lower()))} "
    try:
        aliases = load_origin_aliases()
    except Exception:  # an unreadable alias file must not stop the central pick
        aliases = {}
    scored: list[tuple[float, dict]] = []
    for claim in claims or []:
        score = _title_overlap_score(claim, title_tokens)
        if score > 0:
            scored.append((score, claim))
    if not scored:
        return None
    best_score = max(score for score, _ in scored)
    ranked: list[tuple[int, int, float, int, str, dict]] = []
    for score, claim in scored:
        speaker_named = _headline_names_verified_speaker(claim, title_keys, aliases)
        if speaker_named:
            floor = max(_MIN_SPEAKER_CENTRAL_TOKENS, _SPEAKER_CENTRAL_FRACTION * best_score)
            if score < floor and score < 0.8 * best_score:
                continue
        elif score < 0.8 * best_score:
            continue
        origin_key = _origin_key(claim.get("origin"))
        named = bool(origin_key) and origin_key != UNSTATED_ORIGIN
        confirmed_named = 1 if str(claim.get("kind")) == "confirmed" and named else 0
        length = len(str(claim.get("claim", ""))) + len(str(claim.get("value", "")))
        ranked.append(
            (1 if speaker_named else 0, confirmed_named, score, length, str(claim.get("claim", "")), claim)
        )
    ranked.sort(key=lambda item: item[:5])
    return ranked[-1][5]


def _claim_source_keys(claim: dict) -> set[str]:
    urls = claim.get("source_urls") or [claim.get("source_url")]
    return {_source_url_key(url) for url in urls if url}


def _agreeing_sources(claim: dict, claims: list[dict]) -> int:
    """How many outlets beyond the first state ``claim``'s fact, itself included.

    A claim merged from several sources already counts them. Another claim agrees when its
    wording overlaps at least the corroboration cutoff or it states the same value, and the
    two state no contradicting figures or dates.
    """
    sources = _claim_source_keys(claim)
    for other in claims or []:
        if other is claim or other.get("kind") not in CORROBORATING_KINDS:
            continue
        keys = _claim_source_keys(other)
        if not keys:
            continue
        if (
            _overlap_score(other, claim) >= _corroboration_overlap() or _values_agree(other, claim)
        ) and not _claims_conflict(other, claim):
            sources |= keys
    return max(len(sources) - 1, 0)


def alternative_central(claims: list[dict], title: str, chosen: dict | None) -> Optional[dict]:
    """The claim to judge instead when the headline's claim cannot be confirmed.

    A headline with two halves ("X is official, Y still unknown") can make the half no other
    outlet states the central claim, and a story is confirmed only by what a second outlet also
    reports. This is the claim that shares at least half as much of the headline as the best
    one does and is stated by another source, by wording (``corroboration_overlap``) or by the
    same value. It is only ever used for a story that would otherwise stay unconfirmed, so a
    story that confirms on its headline claim is never touched. Most-agreed, then closest to
    the headline, then longest wins; None when nothing qualifies.
    """
    title_tokens = _word_tokens(str(title or ""))
    if not title_tokens or chosen is None:
        return None
    scored = [(_title_overlap_score(claim, title_tokens), claim) for claim in claims or []]
    best = max((score for score, _claim in scored), default=0)
    if best <= 0:
        return None
    options = [
        (_agreeing_sources(claim, claims), score, len(str(claim.get("claim", ""))), index, claim)
        for index, (score, claim) in enumerate(scored)
        if claim is not chosen and score >= 0.5 * best
    ]
    options = [option for option in options if option[0] >= 1]
    if not options:
        return None
    return max(options, key=lambda option: option[:4])[4]


#: How much of the shared wording two claims must share -- the Jaccard overlap
#: over the content words of their text plus value -- before the one counts as
#: corroborating the other's fact. Overridable through
#: ``facts.corroboration_overlap`` in config.yaml.
DEFAULT_CORROBORATION_OVERLAP = 0.5


def _corroboration_overlap() -> float:
    """The configured Jaccard threshold for corroborating the central fact."""
    config = load_config().get("facts") or {}
    try:
        value = float(config.get("corroboration_overlap", DEFAULT_CORROBORATION_OVERLAP))
    except (TypeError, ValueError):
        value = DEFAULT_CORROBORATION_OVERLAP
    return min(max(value, 0.0), 1.0)


def _corroboration_words(claim: dict) -> set[str]:
    """Content words of a claim's text and value for corroboration overlap.

    Lowercased, diacritics folded and stop words dropped; plain word forms (no
    stemming) so the Jaccard overlap reflects wording the two claims literally
    share.
    """
    text = f"{claim.get('claim', '')} {claim.get('value', '')}"
    folded = cluster.strip_diacritics(str(text or "")).lower()
    return {
        token
        for token in re.findall(r"[a-z0-9]+", folded)
        if token not in _STOP_WORDS
    }


def _claim_hard_tokens(claim: dict) -> tuple[set[str], set[str]]:
    """The figures and month names a claim's value states."""
    tokens = _figure_and_month_tokens(claim.get("value"))
    return tokens - _MONTHS, tokens & _MONTHS


def _claims_conflict(a: dict, b: dict) -> bool:
    """True when two claims state figures or dates that contradict each other."""
    a_numbers, a_months = _claim_hard_tokens(a)
    b_numbers, b_months = _claim_hard_tokens(b)
    if a_numbers and b_numbers and not _figures_agree(a_numbers, b_numbers):
        return True
    if a_months and b_months and not (a_months & b_months):
        return True
    return False


def _overlap_score(candidate: dict, central: dict) -> float:
    """Raw Jaccard overlap of two claims' content words, or ``0.0`` when empty."""
    candidate_words = _corroboration_words(candidate)
    central_words = _corroboration_words(central)
    union = candidate_words | central_words
    if not union:
        return 0.0
    return len(candidate_words & central_words) / len(union)


def _claim_all_hard_tokens(claim: dict) -> tuple[set[str], set[str]]:
    """The figures and month names a claim's text *and* value state."""
    text = f"{claim.get('claim', '')} {claim.get('value', '')}"
    numbers: set[str] = set()
    months: set[str] = set()
    for token in re.findall(r"[a-z0-9]+", str(text or "").lower()):
        if token in _MONTHS:
            months.add(token)
            continue
        digits = re.match(r"^\d+", token)
        if digits:
            numbers.add(digits.group(0))
    return numbers, months


def _containment_score(candidate: dict, central: dict) -> float:
    """``1.0`` when the shorter claim's content words sit inside the longer one.

    A shorter restatement ("Fortnite is coming to Linux") is corroborated by a
    longer version of the same fact that adds context ("... once Epic improves
    Easy Anti-Cheat"), even though the extra words dilute the Jaccard overlap.
    Requires at least three content words so a two-word phrase cannot stand in
    for any claim that happens to contain it.
    """
    candidate_words = _corroboration_words(candidate)
    central_words = _corroboration_words(central)
    if not candidate_words or not central_words:
        return 0.0
    shorter, longer = (
        (candidate_words, central_words)
        if len(candidate_words) <= len(central_words)
        else (central_words, candidate_words)
    )
    if len(shorter) < 3 or not shorter <= longer:
        return 0.0
    return 1.0


def _central_adds_hard_token(candidate: dict, central: dict) -> bool:
    """True when the central claim states a figure or month the candidate omits.

    "coming to Linux in March" is a different fact from "coming to Linux": the
    month in the central claim is not restated by the candidate, so the candidate
    must not be read as corroborating it.
    """
    candidate_numbers, candidate_months = _claim_all_hard_tokens(candidate)
    central_numbers, central_months = _claim_all_hard_tokens(central)
    return bool((central_numbers - candidate_numbers) or (central_months - candidate_months))


#: Two claims state the same value when their value words are this close (Jaccard) ...
_VALUE_AGREE_OVERLAP = 0.8
#: ... and the claims themselves share this much wording (Jaccard) and at least two words.
_VALUE_AGREE_TEXT_OVERLAP = 0.2


def _words_of(text: object) -> set[str]:
    folded = cluster.strip_diacritics(str(text or "")).lower()
    return {token for token in re.findall(r"[a-z0-9]+", folded) if token not in _STOP_WORDS}


def _values_agree(candidate: dict, central: dict) -> bool:
    """Whether two claims state the same *value* about the same subject.

    Outlets word the same news differently, so the overlap of whole claims can sit
    well under the corroboration cutoff while both state the identical title, name or
    figure ("The next entry is titled The Elder Scrolls VI: Sentinel" and "The full
    title is officially revealed as The Elder Scrolls VI" both give the value "The
    Elder Scrolls VI: Sentinel"). Such a pair agrees when the values are (nearly)
    identical and share at least two words that are not figures, so a bare number never
    counts, and the claims share at least two words and a fifth of their wording, so two
    unrelated claims that happen to hold the same name do not.
    """
    a, b = _words_of(candidate.get("value")), _words_of(central.get("value"))
    if not a or not b or len(a & b) / len(a | b) < _VALUE_AGREE_OVERLAP:
        return False
    if len({word for word in a & b if not word.isdigit()}) < 2:
        return False
    ta, tb = _words_of(candidate.get("claim")), _words_of(central.get("claim"))
    shared = ta & tb
    return len(shared) >= 2 and len(shared) / len(ta | tb) >= _VALUE_AGREE_TEXT_OVERLAP


def corroboration_score(
    candidate: dict, central: dict, *, entities: list[str] | None = None
) -> float:
    """The overlap by which ``candidate`` corroborates ``central``, or ``0.0``.

    The score is the Jaccard overlap of the two claims' content words (claim
    text plus value). It counts only when it reaches ``facts.corroboration_overlap``,
    the two claims state no contradicting figures or dates, and the candidate
    names at least one of the story's primary entities.
    """
    score = _overlap_score(candidate, central)
    if score < _corroboration_overlap():
        score = _containment_score(candidate, central)
    if score < _corroboration_overlap() and _values_agree(candidate, central):
        score = _corroboration_overlap()
    if score < _corroboration_overlap():
        return 0.0
    if _claims_conflict(candidate, central):
        return 0.0
    if _central_adds_hard_token(candidate, central):
        return 0.0
    if entities:
        text = f"{candidate.get('claim', '')} {candidate.get('value', '')}"
        if not any(_claim_names_entity(text, entity) for entity in entities):
            return 0.0
    return score


def corroborating_claims(
    claims: list[dict],
    central: dict,
    *,
    exclude: Iterable[dict] | None = None,
    entities: list[str] | None = None,
) -> list[tuple[float, dict]]:
    """The best corroborating claim per other source, with its overlap score.

    ``claims`` are the story's extracted claims; ``exclude`` names the central
    fact's own claims (already represented in its versions). For every other
    source the single best-matching claim that reaches the corroboration
    threshold is returned as ``(score, claim)``, sorted by source URL for stable
    output.
    """
    excluded_ids = {id(claim) for claim in (exclude or [])}
    best_by_source: dict[str, tuple[float, dict]] = {}
    for claim in claims or []:
        if id(claim) in excluded_ids:
            continue
        if claim.get("kind") not in CORROBORATING_KINDS:
            continue
        score = corroboration_score(claim, central, entities=entities)
        if score <= 0.0:
            continue
        url_key = _claim_source_url_key(claim)
        current = best_by_source.get(url_key)
        if current is None or score > current[0]:
            best_by_source[url_key] = (score, claim)
    return [best_by_source[key] for key in sorted(best_by_source)]


# --- model-assisted fact grouping and evidence confirmation ------------------


def grouping_items(claims: list[dict], sources: list[dict]) -> list[dict]:
    """One grouping item per claim: a stable id, its source id and the claim.

    Claim ids are ``c<index>`` in the order of ``claims`` and source ids are
    ``s<index>`` in the order of ``sources``; the grouper sees only these ids
    and the (clipped) labels, never a source body.
    """
    source_ids = {
        _source_url_key(source.get("link")): f"s{index}"
        for index, source in enumerate(sources or [])
    }
    items: list[dict] = []
    for index, claim in enumerate(claims or []):
        url_key = _source_url_key(claim.get("source_url"))
        items.append(
            {
                "id": f"c{index}",
                "source_id": source_ids.get(url_key, url_key or f"s{index}"),
                "claim": claim,
            }
        )
    return items


def _item_summary(item: dict) -> dict:
    claim = item.get("claim") or {}
    label = f"{claim.get('claim', '')} {claim.get('value', '')}".strip()
    return {
        "id": item["id"],
        "source_id": item["source_id"],
        "label": _clip_field(label, GROUPING_LABEL_CHARS),
    }


def _claim_owner(claim: dict, by_url: dict[str, dict]) -> str:
    """The distinct owner behind a claim's source, falling back to its URL key."""
    source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
    return _origin_key(source.get("owner")) or _source_url_key(claim.get("source_url"))


def _claim_primary_entities(claim: dict, entities: list[str] | None) -> set[str]:
    """The story's primary entities a claim names in its text or value."""
    text = f"{claim.get('claim', '')} {claim.get('value', '')}"
    return {entity for entity in (entities or []) if _claim_names_entity(text, entity)}


#: Content words a cross-source pair must share before a member that omits
#: the story's entity inherits it from the members that name it.
_GROUP_MIN_SHARED_WORDS = 3


def _member_entity_support(
    claim: dict,
    members: list[dict],
    entities: list[str] | None,
    source_titles: dict[str, str] | None,
) -> set[str]:
    """The primary entities that support this member of a group.

    A member is supported by an entity when (a) its label or value names the
    entity, (b) the title of its own source names it -- the same rule
    coherence applies to a claim from an on-topic source, so a claim about
    "the update" stays on-topic when its article is about the game -- or
    (c) another member names the entity and some pair of members from
    different sources shares at least three content words.
    """
    text = f"{claim.get('claim', '')} {claim.get('value', '')}"
    supported = {
        entity for entity in (entities or []) if _claim_names_entity(text, entity)
    }
    remaining = [entity for entity in (entities or []) if entity not in supported]
    if not remaining:
        return supported
    title = (source_titles or {}).get(_source_url_key(claim.get("source_url")), "")
    if title:
        supported.update(
            entity for entity in remaining if _claim_names_entity(title, entity)
        )
        remaining = [entity for entity in remaining if entity not in supported]
    if not remaining:
        return supported
    named_elsewhere = {
        entity
        for entity in remaining
        if any(
            _claim_names_entity(f"{m.get('claim', '')} {m.get('value', '')}", entity)
            for m in members
            if m is not claim
        )
    }
    if not named_elsewhere:
        return supported
    word_sets = [
        (
            _source_url_key(m.get("source_url")),
            gates._content_words(
                _grounding_normalize(f"{m.get('claim', '')} {m.get('value', '')}")
            ),
        )
        for m in members
    ]
    cross_source_overlap = any(
        len(first_words & second_words) >= _GROUP_MIN_SHARED_WORDS
        for index, (first_key, first_words) in enumerate(word_sets)
        for second_key, second_words in word_sets[index + 1:]
        if first_key != second_key
    )
    if cross_source_overlap:
        supported.update(named_elsewhere)
    return supported


def group_reason(
    members: list[dict],
    entities: list[str] | None,
    source_titles: dict[str, str] | None = None,
) -> str:
    """Why a returned group is not an accepted cross-source restatement.

    Empty string means the group passes every guard: at least two claims from
    two different sources, every member supported by a primary entity (its own
    label or value names it, its source's title names it, or another member
    names it while the group shares enough content words across sources),
    no contradicting figures or dates, and no rumor/opinion mixed with a
    confirmed claim.
    """
    if len(members) < 2:
        return "fewer than two claims"
    sources = {_source_url_key(claim.get("source_url")) for claim in members}
    if len(sources) < 2:
        return "all claims come from one source"
    for claim in members:
        if not _member_entity_support(claim, members, entities, source_titles):
            return "the claims name no shared primary entity"
    for index, first in enumerate(members):
        for second in members[index + 1 :]:
            if _claims_conflict(first, second):
                return "the claims state conflicting figures or dates"
    kinds = {str(claim.get("kind")) for claim in members}
    if kinds & {"rumor", "opinion"} and "confirmed" in kinds:
        return "a rumor or opinion is grouped with a confirmed claim"
    return ""


def apply_group_guards(
    groups: list[list[str]],
    items: list[dict],
    entities: list[str] | None,
    source_titles: dict[str, str] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Validate the model's id groups in code, returning (accepted, dropped).

    Unknown ids are ignored, each id is kept in at most one group, and a group
    that fails :func:`group_reason` is dropped with that reason.
    """
    item_by_id = {item["id"]: item for item in items}
    used: set[str] = set()
    accepted: list[dict] = []
    dropped: list[dict] = []
    for ids in groups or []:
        known = [identifier for identifier in ids if identifier in item_by_id]
        unique = [identifier for identifier in known if identifier not in used]
        used.update(unique)
        if len(unique) < 2:
            if known:
                dropped.append({"ids": known, "reason": "fewer than two usable claims"})
            continue
        members = [item_by_id[identifier]["claim"] for identifier in unique]
        reason = group_reason(members, entities, source_titles)
        if reason:
            dropped.append({"ids": unique, "reason": reason})
            continue
        accepted.append({"ids": unique, "claims": members})
    return accepted, dropped


def _empty_group_record() -> dict:
    return {"groups": [], "dropped": [], "claims": [], "failed": None}


def group_facts(
    claims: list[dict],
    sources: list[dict],
    *,
    generate: Callable[..., Generation],
    run_state: RunState | None = None,
    model_call_budget: int | None = None,
    exclude_families: set[str] | None = None,
    entities: list[str] | None = None,
) -> dict:
    """Group the claims with one model call, then validate the groups in code.

    The call runs only when at least two distinct sources contributed a claim
    and the model-call budget still allows it. The grouper's family is excluded
    from the extractor's when possible, so a grouped fact is not merely the
    extractor agreeing with itself. A model, transport or schema failure is
    recorded and yields no accepted groups -- the candidate still continues.
    """
    items = grouping_items(claims, sources)
    record = {
        "groups": [],
        "dropped": [],
        "claims": [_item_summary(item) for item in items],
        "failed": None,
    }
    if len({item["source_id"] for item in items}) < 2:
        record["failed"] = "fewer than two sources contributed claims"
        return record
    if (
        run_state is not None
        and model_call_budget is not None
        and run_state.calls >= model_call_budget
    ):
        record["failed"] = "model-call budget spent before grouping"
        return record
    try:
        generation = generate(
            "verifier",
            build_grouping_prompt(items),
            json_schema=GROUPING_SCHEMA,
            run_state=run_state,
            exclude_families=set(exclude_families or ()),
        )
    except Exception as exc:  # noqa: BLE001 - grouping is best-effort
        record["failed"] = f"grouping call failed: {exc}"
        logger.warning("story grouping call failed: %s", exc)
        return record
    try:
        groups = parse_groups(generation.value)
    except FactsError as exc:
        record["failed"] = f"grouping response invalid: {exc}"
        logger.warning("story grouping response invalid: %s", exc)
        return record
    source_titles = {
        _source_url_key(source.get("link")): str(source.get("title") or "")
        for source in sources or []
    }
    record["groups"], record["dropped"] = apply_group_guards(
        groups, items, entities, source_titles
    )
    return record


def fact_groups_sheet(record: dict) -> dict:
    """The diagnostics-only sheet view of a grouping record (ids, no bodies)."""
    return {
        "accepted": [{"ids": list(group["ids"])} for group in record.get("groups") or []],
        "dropped": [
            {"ids": list(entry.get("ids") or []), "reason": entry.get("reason")}
            for entry in record.get("dropped") or []
        ],
        "claims": list(record.get("claims") or []),
        "failed": record.get("failed"),
    }


def evidence_central_claims(record: dict, central_group: list[dict] | None) -> list[dict]:
    """The central fact's claims for evidence confirmation.

    The accepted group that contains any claim of the central fact (the model's
    answer) is used; when no accepted group does, the code's own central group
    is used, so a story still gets an evidence verdict when grouping failed.
    """
    central_ids = {id(claim) for claim in (central_group or [])}
    for group in record.get("groups") or []:
        members = group.get("claims") or []
        if any(id(claim) in central_ids for claim in members):
            return list(members)
    return list(central_group or [])


DEFAULT_CENTRAL_RESTATEMENT_CANDIDATES = 12


def _central_restatement_settings() -> tuple[bool, int]:
    """``(enabled, max_candidates)`` for the central restatement check."""
    section = load_config().get("facts") or {}
    enabled = section.get("central_restatement_check", True)
    enabled = enabled if isinstance(enabled, bool) else True
    limit = section.get("central_restatement_max_candidates")
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 1:
        limit = DEFAULT_CENTRAL_RESTATEMENT_CANDIDATES
    return enabled, int(limit)


def _single_origin_settings() -> tuple[bool, int]:
    """``(enabled, min_owners)`` for the single-origin draft rule (off unless configured)."""
    section = load_config().get("facts") or {}
    enabled = section.get("single_origin_drafts", False)
    enabled = enabled if isinstance(enabled, bool) else False
    owners = section.get("single_origin_min_owners", 2)
    if isinstance(owners, bool) or not isinstance(owners, (int, float)) or owners < 2:
        owners = 2
    return enabled, int(owners)


def _evidence_entries(claim: dict) -> list[dict]:
    evidence = claim.get("evidence")
    if isinstance(evidence, dict):
        return [evidence]
    return [entry for entry in (evidence or []) if isinstance(entry, dict)]


def _verified_speaker(claim: dict) -> str:
    """The person or organization a claim's verified evidence names, or ""."""
    for entry in _evidence_entries(claim):
        speaker = str(entry.get("speaker") or "").strip()
        speaker_type = _normalize_speaker_type(entry.get("speaker_type") or claim.get("speaker_type"))
        if entry.get("ok") and speaker and speaker_type in ("person", "organization"):
            return speaker
    return ""


def restatement_candidates(
    kept: list[dict],
    central_members: list[dict],
    sources_by_url: dict[str, dict],
    *,
    max_candidates: int = DEFAULT_CENTRAL_RESTATEMENT_CANDIDATES,
) -> list[tuple[str, dict]]:
    """Claims that could corroborate the central fact: ``(claim id, claim)`` pairs.

    A candidate is a first-party-kind claim with a named, verified speaker, from
    an owner that gives the central group no verified claim yet. A claim with
    failed evidence, a rumor or opinion, or a second claim from an owner the
    central group already counts adds nothing a second owner could confirm.
    """
    member_ids = {id(claim) for claim in central_members}
    verified_owners = {
        _claim_owner(claim, sources_by_url)
        for claim in central_members
        if _verified_speaker(claim)
    }
    rank = {"confirmed": 0, "statement": 1, "reported": 2}
    found: list[tuple[int, int, str, dict]] = []
    for index, claim in enumerate(kept):
        if id(claim) in member_ids:
            continue
        if str(claim.get("kind")) not in FIRST_PARTY_KINDS or not _verified_speaker(claim):
            continue
        if _claim_owner(claim, sources_by_url) in verified_owners:
            continue
        found.append((rank.get(str(claim.get("kind")), 3), index, f"c{index}", claim))
    found.sort(key=lambda item: item[:2])
    return [(cid, claim) for _rank, _index, cid, claim in found[:max_candidates]]


def _claim_sentence(claim: dict) -> str:
    """The sentence a claim cites, clipped for a prompt; "" when it cites none."""
    quote = " ".join(str(claim.get("quote") or "").split())
    return _clip_field(quote, RESTATEMENT_SENTENCE_CHARS) if quote else ""


def _central_sentence(central_members: list[dict]) -> str:
    """The sentence of the central group's best-evidenced claim (verified first)."""
    ordered = sorted(central_members, key=lambda claim: 0 if _verified_speaker(claim) else 1)
    for claim in ordered:
        sentence = _claim_sentence(claim)
        if sentence:
            return sentence
    return ""


def build_restatement_prompt(
    central: dict,
    candidates: list[tuple[str, dict]],
    source_ids: dict[str, str],
    central_sentence: str = "",
) -> str:
    label = f"{central.get('claim', '')} {central.get('value', '')}"
    parts = [RESTATEMENT_INSTRUCTION, "", f"CENTRAL CLAIM: {_clip_field(label, GROUPING_LABEL_CHARS)}"]
    if central_sentence:
        parts.append(f'  sentence: "{central_sentence}"')
    parts += ["", "CANDIDATES:"]
    for cid, claim in candidates:
        text = f"{claim.get('claim', '')} {claim.get('value', '')}"
        source_id = source_ids.get(_source_url_key(claim.get("source_url")), "s?")
        parts.append(
            f"- {cid} | {source_id} | said by {_verified_speaker(claim)} | "
            f"{_clip_field(text, GROUPING_LABEL_CHARS)}"
        )
        sentence = _claim_sentence(claim)
        if sentence:
            parts.append(f'    sentence: "{sentence}"')
    return "\n".join(parts)


def parse_restatement_ids(value: Any, allowed: set[str]) -> list[str]:
    """The offered ids a restatement response selected; raise on a malformed shape."""
    ids = value.get("ids") if isinstance(value, dict) else None
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise FactsError("restatement response is not {'ids': [str, ...]}")
    chosen: list[str] = []
    for item in ids:
        item = item.strip()
        if item in allowed and item not in chosen:
            chosen.append(item)
    return chosen


def central_restatements(
    kept: list[dict],
    central: dict,
    central_members: list[dict],
    sources: list[dict],
    sources_by_url: dict[str, dict],
    *,
    generate: Callable[..., Generation],
    run_state: RunState | None = None,
    model_call_budget: int | None = None,
    exclude_families: set[str] | None = None,
    max_candidates: int = DEFAULT_CENTRAL_RESTATEMENT_CANDIDATES,
) -> dict:
    """Ask which verified claims from other outlets restate the central fact.

    The grouping call partitions every claim in one shot and sometimes misses an
    obvious pairing, leaving the central claim alone in its group. This asks the
    narrower question, once, and only about claims a second owner could confirm
    with: each candidate already carries a named, verified speaker. The answer
    only ever picks among the offered ids. Failure never fails the story; the
    record keeps the reason and the confirmation stays as it was.
    """
    record: dict = {"asked": [], "accepted": [], "claims": [], "failed": None, "labels": {}}
    candidates = restatement_candidates(
        kept, central_members, sources_by_url, max_candidates=max_candidates
    )
    if not candidates:
        return record
    record["asked"] = [cid for cid, _claim in candidates]
    # What was asked, kept so the decision can be audited from the saved sheet.
    record["labels"] = {
        cid: _clip_field(f"{claim.get('claim', '')} | {claim.get('value', '')}", 110)
        for cid, claim in candidates
    }
    if (
        run_state is not None
        and model_call_budget is not None
        and run_state.calls >= model_call_budget
    ):
        record["failed"] = "model-call budget spent before the restatement check"
        return record
    source_ids = {
        _source_url_key(source.get("link")): f"s{index}"
        for index, source in enumerate(sources or [])
    }
    try:
        generation = generate(
            "verifier",
            build_restatement_prompt(
                central, candidates, source_ids, _central_sentence(central_members)
            ),
            json_schema=RESTATEMENT_SCHEMA,
            run_state=run_state,
            exclude_families=set(exclude_families or ()),
        )
        accepted = parse_restatement_ids(generation.value, set(record["asked"]))
    except Exception as exc:  # noqa: BLE001 - the check is best-effort
        record["failed"] = f"restatement check failed: {exc}"
        logger.warning("story restatement check failed: %s", exc)
        return record
    by_id = dict(candidates)
    record["accepted"] = accepted
    record["claims"] = [by_id[cid] for cid in accepted]
    return record


#: Words that mark an affiliation as a past one: a former employee never speaks
#: for the company.
_FORMER_RE = re.compile(r"\b(?:former|formerly|ex|onetime|one-time)\b", re.IGNORECASE)


def _affiliation_stated_in_evidence(evidence: dict, organization: str, aliases: dict[str, str]) -> bool:
    """True when the claim's own verified evidence names the speaker's organization.

    "Jeff Fisher, the senior vice president of Nvidia's GeForce business unit,
    has denied" states the affiliation in the attribution; "Jeff Fisher, senior
    vice president of NVIDIA's personal computing business, told Taiwanese media
    ... that the rumors aren't true" states it in the quoted sentence. An article
    that names the company elsewhere does not, and text that says "former" or
    "ex-" never counts.
    """
    text = " ".join(str(evidence.get(key) or "") for key in ("attribution_quote", "quote"))
    if not text.strip() or _FORMER_RE.search(text):
        return False
    return _origin_in_text(organization, text, aliases)


#: A founder or head of the organization: what makes their press-release words the company's own.
_LEAD_ROLE = r"(?:co-?founder|founder|ceo|chief executive|president|head|boss|studio head|creative director)"
_LEAD_VERB = r"(?:founded|co-?founded|formed|heads|runs|leads|started)"


def _leadership_stated_in_source(text: object, organization: str, speaker: object, aliases: dict[str, str]) -> bool:
    """True when the source text says the speaker founded, heads or leads ``organization``.

    2026-12-02: Absurd Ventures announced its second game through a press release quoting its
    founder, Dan Houser. Each outlet stated the link elsewhere in its article ("Absurd Ventures,
    the company founded by ... Dan Houser"; "Dan Houser and Lazlow Jones ... formed Absurd
    Ventures"), never inside the quoted sentence, so the studio's own announcement was held as
    a one-person relayed report. Only the same sentence counts, and a "former" or "ex-" role
    never does.
    """
    body = _normalize_evidence(text).replace("’", "'")
    org_names = {name for name in _origin_names(organization, aliases) if name}
    full = _normalize_evidence(_origin_display(speaker) or speaker)
    if not body or not org_names or len(full.split()) < 2:
        return False
    person = rf"(?:{re.escape(full)}|{re.escape(full.split()[-1])})"
    who = re.escape(full)
    for sentence in re.split(r"(?<=[.!?])\s+", body):
        for org in org_names:
            name = re.escape(org)
            patterns = (
                rf"(?<![a-z0-9]){name}, the (?:company|studio|developer|publisher)[^.]{{0,40}}? (?:founded|co-?founded|led|run|headed) by [^.]{{0,80}}?{person}(?![a-z0-9])",
                rf"(?<![a-z0-9]){who}(?: and [^.]{{0,40}}?)?[^.]{{0,60}}? {_LEAD_VERB} {name}(?![a-z0-9])",
                rf"(?<![a-z0-9]){who}, (?:the )?{_LEAD_ROLE} (?:of|at) {name}(?![a-z0-9])",
                rf"(?<![a-z0-9]){name}(?:'s?)? {_LEAD_ROLE} {who}(?![a-z0-9])",
                rf"(?<![a-z0-9]){who}'s (?:company|studio) {name}(?![a-z0-9])",
            )
            for pattern in patterns:
                match = re.search(pattern, sentence)
                if match and not _FORMER_RE.search(match.group(0)):
                    return True
    return False


def _led_organization(
    text: object, speaker: object, organizations: Iterable[str], aliases: dict[str, str]
) -> str:
    """The one organization the source's text says ``speaker`` founded, heads or leads, or "".

    Fills an affiliation the extractor left out: "Pearl Abyss's CEO Heo Jin-young has
    announced" was stored without one (2026-12-24), so the company's own announcement
    counted as one person's. Two different organizations are no answer.
    """
    body = _normalize_evidence(text)
    found = {
        canonicalize_origin(org, aliases)
        for org in organizations
        if org
        and org in body
        and _leadership_stated_in_source(text, org, speaker, aliases)
    }
    return found.pop() if len(found) == 1 else ""


#: What one source may confirm on its own (``sources[].trusted_for`` in config.yaml,
#: docs/PLAN.md stage 6, owner-requested 2026-12-02). Tier 1 stays the companies' own
#: sites: a trusted outlet confirms only its own first-hand work, never what it relays.
TRUSTED_AREAS = ("own_tests", "match_results", "interviews")
#: The outlet's own voice: no speaker, "we", or the outlet itself.
_OWN_VOICE_SPEAKERS = {"", "we", "us", "our team", UNSTATED_ORIGIN}
#: "we tested", "our benchmarks show", "in our testing" -- the outlet's own measurement.
_OWN_TEST_RE = re.compile(
    r"\b(?:we|our|us)\b[^.!?]{0,80}?\b(?:test(?:ed|ing|s)?|benchmark(?:ed|ing|s)?|measur(?:ed|ing|ements?)|ran)\b"
    r"|\bin our (?:testing|tests|benchmarks|review)\b"
)
#: A match score ("2-1", "13:11") and a result verb.
_MATCH_SCORE_RE = re.compile(r"(?<![\d.])\d{1,2}\s*[-:]\s*\d{1,2}(?![\d.])")
_MATCH_VERB_RE = re.compile(
    r"\b(?:won|wins?|beat|beats|defeat(?:ed|s)?|swept|sweeps|eliminat(?:ed|es)|advanc(?:ed|es)|"
    r"clinch(?:ed|es)?|lost|loses|victory|triumph(?:ed|s)?)\b"
)


def trusted_areas(source_name: object) -> set[str]:
    """The areas config.yaml trusts this source for on its own (empty for most sources)."""
    name = str(source_name or "").strip().lower()
    if not name:
        return set()
    for entry in load_config().get("sources") or []:
        if isinstance(entry, dict) and str(entry.get("name") or "").strip().lower() == name:
            return {str(area) for area in (entry.get("trusted_for") or []) if area in TRUSTED_AREAS}
    return set()


def _interview_cue(texts: list[str], outlet: str, names: set[str]) -> bool:
    """The outlet's own interview: "told Eurogamer", "in an interview with us", next to the speaker.

    ``texts`` are normalized: the claim's attribution and quote (a cue there needs no name
    check, it is the claim's own credit) come first, then the source text, where a cue counts
    only in a sentence that names the speaker.
    """
    key = _normalize_evidence(outlet)
    if not key:
        return False
    who = rf"(?:{re.escape(key)}|us)"
    cue = re.compile(
        rf"\b(?:told|telling|speaking (?:to|with)|spoke (?:to|with)|sat down with|"
        rf"in an? (?:interview|conversation|chat) with)\s+(?:the\s+)?{who}(?![a-z0-9])"
        rf"|(?<![a-z0-9]){re.escape(key)}(?:'s)?\s+(?:spoke (?:to|with)|sat down with|interviewed|interview with)\b"
    )
    *own, text = texts
    if any(cue.search(part) for part in own if part):
        return True
    for sentence in re.split(r"(?<=[.!?])\s+", text or ""):
        if cue.search(sentence) and any(
            re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", sentence) for name in names if name
        ):
            return True
    return False


def trusted_outlet_confirmation(
    claims: list[dict], by_url: dict[str, dict], aliases: dict[str, str] | None = None
) -> dict | None:
    """The central fact is a trusted outlet's own first-hand work: ``{outlet, area, speaker}`` or None.

    * ``interviews`` -- a named person or organization said it to that outlet (verified
      evidence, a statement/confirmed/reported claim, and the outlet's text says the speaker
      told or spoke to it). Written as the speaker's words, credited "told <outlet>".
    * ``own_tests`` -- the outlet's own measurement in its own voice ("we tested ...").
    * ``match_results`` -- a match result with a score, in the outlet's own voice.

    A rumor or opinion never counts, a tier-3 page never counts, and what the outlet relays
    from someone else is not its own work, so leaks still need independent confirmation.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    for claim in claims or []:
        evidence = claim.get("evidence")
        if not isinstance(evidence, dict) or not evidence.get("quote_found"):
            continue
        source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
        try:
            if int(source.get("tier") or 0) == 3:
                continue
        except (TypeError, ValueError):
            continue
        outlet = str(source.get("source_name") or "").strip()
        areas = trusted_areas(outlet)
        kind = str(claim.get("kind") or "")
        if not areas or kind not in FIRST_PARTY_KINDS:
            continue
        speaker = str(claim.get("speaker") or claim.get("origin") or "").strip()
        speaker_type = _normalize_speaker_type(claim.get("speaker_type"))
        quote = _normalize_evidence(claim.get("quote"))
        if (
            "interviews" in areas
            and evidence.get("ok")
            and speaker_type in ("person", "organization")
            and speaker
            and not _is_anonymous_origin(speaker, aliases)
            and not _is_publication(speaker, source)
        ):
            names = _evidence_speaker_names(speaker, aliases, speaker_type=speaker_type)
            texts = [_normalize_evidence(claim.get("attribution_quote")), quote, _normalize_evidence(source.get("text"))]
            if _interview_cue(texts, outlet, names):
                return {"outlet": outlet, "area": "interviews", "speaker": speaker}
            continue
        own_voice = (
            _origin_key(speaker) in _OWN_VOICE_SPEAKERS
            or bool(evidence.get("self_reference"))
            or _is_publication(speaker, source)
        )
        if not own_voice:
            continue
        if "own_tests" in areas and _OWN_TEST_RE.search(quote):
            return {"outlet": outlet, "area": "own_tests", "speaker": outlet}
        if "match_results" in areas and _MATCH_SCORE_RE.search(quote) and _MATCH_VERB_RE.search(quote):
            return {"outlet": outlet, "area": "match_results", "speaker": outlet}
    return None


#: Plain describing words a role phrase may carry and still name no one
#: ("the indie developer", "a solo dev").
_ROLE_DESCRIPTORS = frozenset({"indie", "independent", "solo", "small", "original"})


def _is_bare_role(speaker: object, aliases: dict[str, str]) -> bool:
    """True when a speaker is only a role ("The developer"), never a name.

    Stricter than :func:`_is_coreference_phrase`, which also accepts a longer
    capture that merely ends in a role noun and so would match "Bluespy Studios".
    """
    key = _origin_key(speaker)
    if not key or _is_known_origin_name(key, aliases):
        return False
    words = key.split()
    while words and (words[0] in _COREFERENCE_LEADERS or words[0] in _ROLE_DESCRIPTORS):
        words.pop(0)
    return " ".join(words) in _COREFERENCE_NOUNS


def _role_speaker_organization(claim: dict, source: dict, aliases: dict[str, str]) -> str:
    """The one organization a claim's bare-role speaker stands for in its source, or "".

    The claim's quote is located in the source text, and the role phrase resolves
    by :func:`_nearest_preceding_organization`: only when a single organization
    is named before it. Anything else stays unresolved.
    """
    text = str(source.get("text") or "")

    def find(phrase: object, start: int = 0) -> int:
        words = re.findall(r"\w+", str(phrase or ""))
        if not words:
            return -1
        match = re.compile(r"\b" + r"\W+".join(map(re.escape, words)) + r"\b", re.IGNORECASE).search(text, start)
        return match.start() if match else -1

    quote_at = find(claim.get("quote"))
    cue_at = find(claim.get("attribution_quote"), max(quote_at, 0))
    if cue_at < 0:
        cue_at = quote_at if quote_at >= 0 else find(claim.get("attribution_quote"))
    if cue_at < 0:
        return ""
    return _nearest_preceding_organization(
        text,
        cue_at,
        aliases,
        title=str(source.get("title") or ""),
        outlet=str(source.get("source_name") or ""),
    )


def evidence_confirmation(
    claims: list[dict],
    by_url: dict[str, dict],
    *,
    tier1_confirms: bool = False,
    aliases: dict[str, str] | None = None,
    min_first_party: int | None = None,
    allow_single_origin: bool = False,
    min_single_origin_owners: int = 2,
) -> dict:
    """Confirm the central fact from verified evidence over the central group.

    Every speaker is first resolved to a single canonical identity: through the
    alias and organization files (``data/origins.json``, ``data/orgs.json``),
    then -- for names in neither -- by collapsing names where one is a
    whole-word part of the other, so one organization spelled two ways
    ("remedy", "remedy entertainment") counts as one speaker. A claim whose
    affiliation names an organization counts as that organization, so a person
    and the employer the evidence states are one identity. Two distinct persons
    or organizations with different names stay distinct. A bare role ("The
    developer") is not a name: it counts as the one organization its own source
    names before it, or not at all.

    When those rules fail, ``trusted-outlet`` confirms a central fact that is one trusted
    outlet's own first-hand work (see :func:`trusted_outlet_confirmation`).

    Rules in order: a tier-1 source states the headline claim (unchanged, passed
    in as ``tier1_confirms``); first-party, when ``min_first_party`` distinct
    owners each carry a claim in the group whose stored evidence passed, whose
    ``speaker_type`` is organization (or a person whose own evidence names that
    organization as their employer, never a former one), whose canonical
    identity is the same organization and whose kind may be first party; two-independent-origins,
    when at least two distinct canonical speakers back the group from at least
    two distinct owners. Only claims whose stored evidence ``ok`` is true count,
    so an anonymous speaker, a product, the outlet citing itself or an
    unverified quote never confirms anything. Owners count once.

    A fourth rule, ``single-origin``, applies only when ``allow_single_origin``
    is set and the three rules above all fail: one named person, organization
    or outlet states the central fact in at least ``min_single_origin_owners``
    independent owners' articles (``confirmed``, ``statement`` or ``reported``
    claims only, never a rumor or an opinion). That is a relayed report, not an
    independently confirmed fact; the result says so, names the speaker and the
    outlets, and the caller writes it as that speaker's statement and never
    publishes it without review.
    """
    aliases = load_origin_aliases() if aliases is None else aliases
    if min_first_party is None:
        min_first_party = _min_first_party_sources()
    resolved: list[tuple[str, str, str, str]] = []
    # (canonical, owner, speaker type, kind, speaker as written, outlet name):
    # what the single-origin rule needs to name its speaker and outlets.
    rows: list[tuple[str, str, str, str, str, str]] = []
    verified = 0
    # Organizations a person may be found to lead: the known ones and those this
    # fact is already credited to.
    known_orgs = load_organizations() | {
        _origin_key(claim.get("speaker"))
        for claim in claims or []
        if claim.get("speaker_type") == "organization" and (claim.get("evidence") or {}).get("ok")
    }
    for claim in claims or []:
        evidence = claim.get("evidence")
        if not isinstance(evidence, dict) or not evidence.get("ok"):
            continue
        verified += 1
        speaker = claim.get("speaker") or claim.get("origin")
        # An unnamed descriptor never names an origin, and an outlet citing
        # itself never counts as an independent speaker -- the stored evidence
        # already rejects both, but a claim is guarded here too so neither can
        # slip in through a hand-built sheet.
        evidence = claim.get("evidence")
        first_party = isinstance(evidence, dict) and evidence.get("attribution_mode") == "first_party_site"
        if _is_anonymous_origin(speaker, aliases):
            continue
        source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
        if _is_publication(speaker, source) and not first_party:
            continue
        speaker_type = str(claim.get("speaker_type") or "none")
        affiliation = str(claim.get("affiliation") or "").strip()
        if (
            not first_party
            and affiliation.lower() in ("", UNSTATED_ORIGIN)
            and _is_bare_role(speaker, aliases)
        ):
            # "The developer" beside "Bluespy Studios" is one company, not two
            # independent origins (Draw a Lie, 2026-12-29).
            speaker = _role_speaker_organization(claim, source, aliases)
            if not speaker:
                continue
            speaker_type = "organization"
        owner = _claim_owner(claim, by_url)
        # A stated affiliation names the organization a speaker works for, so
        # the person and that organization are one identity -- but only when the
        # evidence states the affiliation. A first-party own-site speaker also
        # resolves to the owner's canonical organization.
        identity_source = speaker
        affiliated_org = ""
        if speaker_type == "person" and affiliation.lower() in ("", UNSTATED_ORIGIN):
            affiliation = _led_organization(source.get("text"), speaker, known_orgs, aliases)
        if first_party and not affiliation:
            owner = _claim_owner(claim, by_url)
            if owner:
                identity_source = owner
        if affiliation and affiliation.lower() != UNSTATED_ORIGIN:
            canonical_affiliation = canonicalize_origin(affiliation, aliases)
            if (
                canonical_affiliation
                and canonical_affiliation != UNSTATED_ORIGIN
                and not _is_anonymous_origin(canonical_affiliation, aliases)
            ):
                identity_source = canonical_affiliation
                affiliated_org = canonical_affiliation
        canonical = canonicalize_origin(identity_source, aliases)
        if canonical == UNSTATED_ORIGIN:
            continue
        # A named person speaks for their organization -- and so counts toward
        # its first-party confirmation -- only when this claim's own verified
        # evidence names that organization next to them.
        speaks_for_org = bool(
            speaker_type == "person"
            and affiliated_org
            and (
                _affiliation_stated_in_evidence(evidence, affiliated_org, aliases)
                or _leadership_stated_in_source(source.get("text"), affiliated_org, speaker, aliases)
            )
        )
        resolved.append(
            (
                canonical,
                owner,
                speaker_type,
                str(claim.get("kind") or ""),
                speaks_for_org,
            )
        )
        rows.append(
            (
                canonical,
                owner,
                speaker_type,
                str(claim.get("kind") or ""),
                str(speaker or "").strip(),
                str(source.get("source_name") or "").strip(),
            )
        )

    # One organization spelled two ways is one speaker: collapse every canonical
    # name to a single identity before any rule counts it.
    identities = _collapse_origin_identities({canonical for canonical, *_ in resolved})
    identities = _merge_stated_employers(identities, by_url)

    org_owners: dict[str, set[str]] = {}
    speaker_owners: dict[str, set[str]] = {}
    for canonical, owner, speaker_type, kind, speaks_for_org in resolved:
        identity = identities.get(canonical, canonical)
        if (speaker_type == "organization" or speaks_for_org) and kind in FIRST_PARTY_KINDS:
            org_owners.setdefault(identity, set()).add(owner)
        if speaker_type in ("person", "organization", "outlet"):
            speaker_owners.setdefault(identity, set()).add(owner)

    first_party_orgs = sorted(
        org for org, owners in org_owners.items() if len(owners) >= min_first_party
    )
    origins = sorted(speaker_owners)
    speaker_owners_all = set().union(*speaker_owners.values()) if speaker_owners else set()
    if tier1_confirms:
        confirmed, rule = True, "tier1"
        reason = "a tier-1 source states the headline claim"
    elif first_party_orgs:
        confirmed, rule = True, "first-party"
        organization = ", ".join(first_party_orgs)
        owners = set().union(*(org_owners[org] for org in first_party_orgs))
        reason = (
            f"{len(owners)} independent sources attribute the central fact to "
            f"{organization} with verified evidence"
        )
    elif len(origins) >= 2 and len(speaker_owners_all) >= 2:
        confirmed, rule = True, "two-independent-origins"
        reason = "two independent named origins state the central fact"
    else:
        confirmed, rule = False, "unconfirmed"
        reason = "the central fact is not backed by enough verified cross-source evidence"
    trusted = None
    if not confirmed:
        trusted = trusted_outlet_confirmation(claims, by_url, aliases)
        if trusted is not None:
            confirmed, rule = True, "trusted-outlet"
            reason = f"the central fact is {trusted['outlet']}'s own {trusted['area'].replace('_', ' ')}"
    single_origin = None
    if not confirmed and allow_single_origin:
        single_origin = _single_origin(rows, identities, min_single_origin_owners)
        if single_origin is not None:
            confirmed, rule = True, "single-origin"
            reason = (
                f"{single_origin['speaker']} is the one named origin of the central fact, "
                f"reported by {len(single_origin['owners'])} independent outlets: "
                "a relayed report, not an independently confirmed fact"
            )
    result = {
        "tier1_sources": 1 if tier1_confirms else 0,
        "tier3_sources": 0,
        "origins": origins,
        "first_party_organizations": first_party_orgs,
        "first_party_sources": max(
            (len(org_owners[org]) for org in first_party_orgs), default=0
        ),
        "single_origin_attributed": len(origins) == 1,
        "verified_claims": verified,
        "rule": rule,
        "confirmed": confirmed,
        "reason": reason,
        "rule_source": "evidence",
    }
    if single_origin is not None:
        result["single_origin"] = single_origin
    if trusted is not None:
        result["trusted_outlet"] = trusted
    return result


#: Month names and their usual short forms, for reading a date out of a sentence.
_MONTH_NUMBERS = {
    name: number
    for number, names in enumerate(
        ("january jan", "february feb", "march mar", "april apr", "may", "june jun", "july jul",
         "august aug", "september sept sep", "october oct", "november nov", "december dec"), 1
    )
    for name in names.split()
}
_MONTH_NAME_RE = "|".join(sorted(_MONTH_NUMBERS, key=len, reverse=True))
_FIGURE_DATE_RE = re.compile(
    rf"\b(?:(?P<day1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<month1>{_MONTH_NAME_RE})\b\.?(?:,?\s+(?P<year1>20\d\d)\b)?"
    rf"|(?P<month2>{_MONTH_NAME_RE})\b\.?\s+(?P<day2>\d{{1,2}})(?:st|nd|rd|th)?\b(?!\d)(?:,?\s+(?P<year2>20\d\d)\b)?"
    rf"|(?P<month3>{_MONTH_NAME_RE})\b\.?,?\s+(?P<year3>20\d\d)\b)",
    re.I,
)
_FIGURE_WORDS = {
    word: number
    for number, word in enumerate(
        "one two three four five six seven eight nine ten".split(), 1
    )
}
_FIGURE_SCALES = {"k": 10**3, "thousand": 10**3, "million": 10**6, "m": 10**6, "billion": 10**9, "bn": 10**9}
_FIGURE_NUMBER = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_FIGURE_MONEY_RE = re.compile(
    rf"(?P<sign>[$\u00a3\u20ac\u20b9\u00a5])\s?(?P<number>{_FIGURE_NUMBER})(?:\s?(?P<scale>thousand|million|billion|bn|k|m)\b)?", re.I
)
_FIGURE_COUNT_RE = re.compile(
    rf"(?<![\w.,$\u00a3\u20ac\u20b9\u00a5])(?:(?P<number>{_FIGURE_NUMBER})|(?P<word>{'|'.join(_FIGURE_WORDS)}))"
    r"(?:[\s-]?(?P<scale>thousand|million|billion)\b|\s?(?P<unit>%|percent\b|fps\b|hz\b|[gt]b\b))",
    re.I,
)
_FIGURE_LARGE_RE = re.compile(r"(?<![\w.,$\u00a3\u20ac\u20b9\u00a5])\d{1,3}(?:,\d{3})+(?![\w,]|\.\d)")


def _specific_figures(text: object) -> set[str]:
    """The dates, prices and counts ``text`` states, each in one spelling.

    "30th June 2027" and "June 30, 2027" are both ``2027-06-30``; "one million" and
    "1,000,000" are both ``1000000``. A bare small number, a year alone or a name with a
    number in it ("Squadron 42", "GTA 6") is not specific and is left out.
    """
    body = str(text or "")
    found: set[str] = set()
    for match in _FIGURE_DATE_RE.finditer(body):
        part = match.groupdict()
        month = part["month1"] or part["month2"] or part["month3"]
        # "may 10" is a verb and a number; the month is always capitalized.
        if not month[:1].isupper():
            continue
        day = part["day1"] or part["day2"]
        year = part["year1"] or part["year2"] or part["year3"] or "????"
        date = f"{year}-{_MONTH_NUMBERS[month.lower()]:02d}"
        found.add(f"{date}-{int(day):02d}" if day else date)

    def amount(number: str, scale: object) -> str:
        value = float(number.replace(",", "")) * _FIGURE_SCALES.get(str(scale or "").lower(), 1)
        return f"{value:.2f}".rstrip("0").rstrip(".")

    for match in _FIGURE_MONEY_RE.finditer(body):
        found.add(match.group("sign") + amount(match.group("number"), match.group("scale")))
    for match in _FIGURE_COUNT_RE.finditer(body):
        number = match.group("number") or str(_FIGURE_WORDS[match.group("word").lower()])
        unit = (match.group("unit") or "").lower().replace("percent", "%")
        found.add(amount(number, match.group("scale")) + unit)
    for match in _FIGURE_LARGE_RE.finditer(body):
        if not re.match(r"[\s-]?(?:thousand|million|billion)\b", body[match.end():], re.I):
            found.add(amount(match.group(0), None))
    # "June 2027 ... June 30, 2027" in one claim is one date, said twice.
    return {
        figure for figure in found if not any(other.startswith(figure + "-") for other in found)
    }


#: Wording that makes a figure a rumor, a guess or someone else's report.
_FIGURE_RUMOR_RE = re.compile(
    r"\b(?:leak(?:s|ed|er|ers)?|rumou?r(?:s|ed)?|insiders?|speculat\w+|datamin\w+|unconfirmed|unannounced|"
    r"seems?|seemed|appears|apparently|might|could|likely|probably|possibly|expect(?:s|ed)?|estimat\w+|predict\w+|analysts?)\b",
    re.I,
)
_FIGURE_RELAY_RE = re.compile(
    r"\b(?:according to|via|citing|cites|as reported by|reported by|first reported|reports that|"
    r"spotted by|sources? (?:say|said|told|claims?))\b",
    re.I,
)
#: News about a person's life, job or conduct never rests on two unattributed reports.
_FIGURE_PEOPLE_RE = re.compile(
    r"\b(?:dies|died|dead|death|passed away|passes away|obituary|aged|arrest\w*|charged with|sued|sues|lawsuit|"
    r"accus\w+|alleg\w+|harass\w+|assault\w*|abuse\w*|convict\w*|sentenced|fired|resign\w*|steps? down|stepped down|"
    r"retir(?:es|ed|ing)|is leaving|has left|has joined|married|divorc\w+|diagnos\w+)\b",
    re.I,
)
#: Outlets the pipeline does not follow but that others often relay.
_RELAYED_OUTLETS = (
    "Bloomberg", "Reuters", "Variety", "Deadline", "The Hollywood Reporter", "Game File", "IGN", "GamesRadar",
    "GamesIndustry.biz", "Windows Central", "VideoCardz", "Phoronix", "Famitsu", "Nikkei", "Wccftech", "MP1st",
    "Digital Foundry", "The Game Post", "Axios", "The New York Times", "The Wall Street Journal", "Financial Times",
)


def _outlet_mentions(text: object) -> set[str]:
    """Every news outlet ``text`` names (case-sensitive: "Polygon" is one, "polygon" is not)."""
    names = {name for name in _RELAYED_OUTLETS}
    for entry in load_config().get("sources") or []:
        if isinstance(entry, dict) and str(entry.get("tier")) != "1":
            names.add(str(entry.get("name") or "").split(" (")[0].strip())
    body = str(text or "")
    return {name for name in names if name and re.search(rf"(?<!\w){re.escape(name)}(?!\w)", body)}


def _matching_figures_enabled() -> bool:
    value = (load_config().get("facts") or {}).get("matching_figures", False)
    return value if isinstance(value, bool) else False


#: Market trackers: a figure of theirs that two outlets repeat is still one origin.
_ANALYST_FIRMS = frozenset({
    "circana", "npd", "npd group", "alinea analytics", "sensor tower", "appmagic", "newzoo", "vg insights",
})


def _plain_figures(claim: dict, source: dict, entities: list[str] | None) -> set[str]:
    """The specific figures ``claim`` states in its outlet's own plain words, or an empty set."""
    evidence = claim.get("evidence")
    if not isinstance(evidence, dict) or not evidence.get("quote_found") or not str(source.get("text") or "").strip():
        return set()
    if claim.get("kind") not in ("confirmed", "reported") or is_absence_claim(claim):
        return set()
    if evidence.get("anonymous") or evidence.get("self_reference") or evidence.get("reason") in (
        "quote does not support claim", "absence claim",
    ):
        return set()
    try:
        if int(source.get("tier") or 3) >= 3:
            return set()
    except (TypeError, ValueError):
        return set()
    # Plainly stated, or credited to a company: a person's or an analyst firm's figure
    # repeated by two outlets is still one origin.
    speaker = str(claim.get("speaker") or "").strip()
    if speaker and not _is_product_origin(speaker, entities):
        key = _origin_key(speaker)
        known = load_organizations() | frozenset(load_organization_aliases())
        if key in _ANALYST_FIRMS or not (key in known or _has_corporate_suffix(speaker)):
            return set()
    quote = str(claim.get("quote") or "")
    wording = " ".join(str(part or "") for part in (quote, claim.get("claim"), claim.get("value"), source.get("title")))
    if (
        _FIGURE_RUMOR_RE.search(wording)
        or _find_hedge(wording, _rumor_hedge_words())
        or _FIGURE_RELAY_RE.search(quote)
        or _FIGURE_PEOPLE_RE.search(wording)
    ):
        return set()
    # The claim itself must state the figure, and so must the outlet's own sentence: a
    # figure beside the claim, or one worked out from "today", is not what it says.
    figures = _specific_figures(claim.get("value"))
    return figures if figures <= _specific_figures(quote) else set()


def _figure_topic(claim: dict, entities: list[str] | None) -> set[str]:
    """What a claim is about, without the story's names and figures ("release", "date")."""
    words = _topic_words(f"{claim.get('claim', '')} {claim.get('value', '')}")
    for entity in entities or []:
        words -= _topic_words(entity)
    return words


def _names_story(claim: dict, entities: list[str] | None) -> bool:
    """True when a claim names the story's subject, in full or by the end of its name.

    The stored name can be a headline phrase ("Star Citizen Spinoff Squadron 42"); its
    last two words ("Squadron 42") name the game too, and "Theft Auto V" is never "VI".
    """
    if _claim_primary_entities(claim, entities):
        return True
    text = f" {_grounding_normalize(claim.get('claim'))} {_grounding_normalize(claim.get('value'))} "
    tails = (_grounding_normalize(entity).split()[-2:] for entity in entities or [])
    return any(len(tail) == 2 and f" {' '.join(tail)} " in text for tail in tails)


def matching_figures_confirmation(
    claims: list[dict],
    central: dict,
    by_url: dict[str, dict],
    *,
    title: object = "",
    entities: list[str] | None = None,
    others: Iterable[dict] = (),
) -> dict | None:
    """Two separately owned outlets state the same figure for the central fact, or None.

    Owner-approved 2026-12-26: PC Gamer and GamingOnLinux both gave June 30, 2027 as
    Squadron 42's release date, and the story was held because neither sentence named the
    studio. ``claims`` are the claims already accepted as the central fact. One of them,
    on the central claim's own topic, and a claim from another owner -- accepted too, or
    one of ``others`` that names the story's entity and is on the same topic -- must state
    exactly the same dates, prices and counts in their own words (:func:`_plain_figures`:
    no rumor wording, no relayed report, nothing about a person). The central claim may
    add no figure of its own, no accepted claim may contradict the date, and neither
    article may name the other outlet or an outlet both name.
    """
    stated = f"{title} {central.get('claim', '')} {central.get('value', '')}"
    if (
        _FIGURE_RUMOR_RE.search(stated)
        or _find_hedge(stated, _rumor_hedge_words())
        or _FIGURE_PEOPLE_RE.search(stated)
        or central.get("kind") not in ("confirmed", "reported")
    ):
        return None

    def stating(candidates: Iterable[dict]) -> list[tuple[dict, dict, set[str]]]:
        found = []
        for claim in candidates or []:
            source = by_url.get(_source_url_key(claim.get("source_url"))) or {}
            figures = _plain_figures(claim, source, entities)
            if figures:
                found.append((claim, source, figures))
        return found

    accepted_ids = {id(claim) for claim in claims or []}
    rows = stating(claims)
    partners = rows + [
        row
        for row in stating(claim for claim in others if id(claim) not in accepted_ids)
        if _names_story(row[0], entities)
    ]
    central_topic = _figure_topic(central, entities)

    def covered(figure: str, by: set[str]) -> bool:
        return any(other == figure or other.startswith(figure + "-") for other in by)

    central_figures = _specific_figures(central.get("value")) | _specific_figures(central.get("claim"))
    for claim, source, figures in rows:
        topic = _figure_topic(claim, entities)
        if claim is not central and len(topic & central_topic) < 2:
            continue
        for other, other_source, other_figures in partners:
            if _claim_owner(claim, by_url) == _claim_owner(other, by_url) or figures != other_figures:
                continue
            if id(other) not in accepted_ids and len(topic & _figure_topic(other, entities)) < 2:
                continue
            if not all(covered(figure, figures) for figure in central_figures):
                continue
            dates = {figure for figure in figures if re.match(r"[\d?]{4}-\d\d", figure)}
            if dates and any(
                re.match(r"[\d?]{4}-\d\d", figure) and not covered(figure, dates)
                for _claim, _source, row in rows
                for figure in row
            ):
                continue
            names = [str(item.get("source_name") or "").strip() for item in (source, other_source)]
            first, second = _outlet_mentions(source.get("text")), _outlet_mentions(other_source.get("text"))
            if names[1] in first or names[0] in second or (first & second) - set(names):
                continue
            return {"figures": sorted(figures), "outlets": names}
    return None


def _merge_stated_employers(identities: dict[str, str], by_url: dict[str, dict]) -> dict[str, str]:
    """Merge a person into the organization a source's own text says they work for.

    PLAN.md stage 6: a person and the organization they speak for count as one
    origin when that link is stated. The extractor's ``affiliation`` field states it
    only sometimes, so the gathered text is read directly: "Bloomberg's Jason
    Schreier" or "Jez Corden of Windows Central" in any source makes those two
    names one identity. Without this, one Bloomberg report confirmed The Elder
    Scrolls 6 story as "two independent origins" (bloomberg, jason schreier) on
    2026-11-29 instead of the single-origin draft it is.
    """
    representatives = sorted(set(identities.values()))
    if len(representatives) < 2:
        return identities
    texts = [
        _normalize_evidence(source.get("text") or "").replace("’", "'")
        for source in (by_url or {}).values()
        if isinstance(source, dict)
    ]
    texts = [text for text in texts if text]
    if not texts:
        return identities
    merged: dict[str, str] = {}
    for person in representatives:
        person_name = _origin_display(person)
        if len(person_name.split()) < 2:
            continue  # a bare single word is too loose to anchor "X's Y"
        for employer in representatives:
            employer_name = _origin_display(employer)
            if employer == person or not employer_name or employer_name in person_name:
                continue
            stated = (
                rf"(?<![a-z0-9]){re.escape(employer_name)}'s {re.escape(person_name)}(?![a-z0-9])",
                rf"(?<![a-z0-9]){re.escape(person_name)},? of {re.escape(employer_name)}(?![a-z0-9])",
            )
            if any(re.search(pattern, text) for pattern in stated for text in texts):
                merged[person] = employer
                break
    if not merged:
        return identities
    return {name: merged.get(rep, rep) for name, rep in identities.items()}


def _single_origin(
    rows: list[tuple[str, str, str, str, str, str]],
    identities: dict[str, str],
    min_owners: int,
) -> dict | None:
    """The one named origin several independent owners attribute the fact to, or None.

    Only a person, organization or outlet counts, and only a claim whose kind
    may be first party. An origin needs ``min_owners`` distinct owners; the most
    widely reported origin wins, and a tie is no pick at all (two different
    origins that tie would already have been two independent origins).
    """
    owners: dict[str, set[str]] = {}
    speakers: dict[str, Counter] = {}
    outlets: dict[str, set[str]] = {}
    for canonical, owner, speaker_type, kind, speaker, outlet in rows:
        if speaker_type not in ("person", "organization", "outlet") or kind not in FIRST_PARTY_KINDS:
            continue
        identity = identities.get(canonical, canonical)
        owners.setdefault(identity, set()).add(owner)
        if speaker:
            speakers.setdefault(identity, Counter())[speaker] += 1
        if outlet:
            outlets.setdefault(identity, set()).add(outlet)
    ranked = sorted(
        ((len(found), identity) for identity, found in owners.items() if len(found) >= min_owners),
        reverse=True,
    )
    if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
        return None
    identity = ranked[0][1]
    named = speakers.get(identity)
    return {
        "origin": identity,
        "speaker": named.most_common(1)[0][0] if named else identity,
        "owners": sorted(owners[identity]),
        "outlets": sorted(outlets.get(identity, ())),
    }


def _preferred_central_index(
    groups: list[list[dict]],
    sources: list[dict],
    title: str,
    *,
    canonical: list[str] | None = None,
    min_overlap: float | None = None,
) -> Optional[tuple[int, str]]:
    """The group to center on, preferring a tier-1 source's own claims.

    A cluster that has a tier-1 source (a company's or platform's own post)
    takes its central claim from that source's claims: the headline-overlap
    pick is restricted to claims the tier-1 source itself wrote, so the fact the
    headline states is the fact the tier-1 source restates, and the other
    outlets' versions corroborate it rather than driving the central wording. A
    tier-1 claim must also restate at least ``min_overlap`` (default
    ``facts.min_central_overlap``) of the seed headline's significant tokens: a
    passing mention is not the headline's fact. Returns ``(group_index,
    url_key)``, or None when no headline is given, no tier-1 claim reaches the
    threshold, or no tier-1 source exists (the plain headline overlap rule
    applies to all claims then).
    """
    title = str(title or "").strip()
    if not title:
        return None
    if canonical is None:
        canonical = canonical_entities(title=title)
    threshold = _min_central_overlap() if min_overlap is None else min_overlap
    units = _headline_significant_units(title, canonical)
    title_tokens = _word_tokens(title)
    tier1_urls = {
        _source_url_key(source.get("link"))
        for source in sources
        if source.get("tier") == 1
    }
    titles = {_source_url_key(source.get("link")): str(source.get("title") or "") for source in sources}
    best: Optional[tuple[int, str]] = None
    best_key = (0, 0, "")
    if tier1_urls:
        for index, group in enumerate(groups):
            for claim in group:
                if _source_url_key(claim.get("source_url")) not in tier1_urls:
                    continue
                if not _headline_restated(
                    claim, title=title, units=units, threshold=threshold,
                    source_title=titles.get(_source_url_key(claim.get("source_url")), ""),
                ):
                    continue
                score = _title_overlap_score(claim, title_tokens)
                key = (
                    score,
                    len(str(claim.get("claim", ""))) + len(str(claim.get("value", ""))),
                    str(claim.get("claim", "")),
                )
                if score > 0 and key > best_key:
                    best, best_key = (
                        (index, _source_url_key(claim.get("source_url"))),
                        key,
                    )
    return best


def _fold_entity(entity: object) -> str:
    """Case- and diacritics-fold an entity so spelling variants count together."""
    return cluster.strip_diacritics(str(entity or "")).lower()


def _accented_char_count(text: str) -> int:
    """Count base characters that carry diacritics ("ō" in "Tōkon")."""
    return sum(
        1
        for char in text
        if unicodedata.combining(char) == 0 and len(unicodedata.normalize("NFKD", char)) > 1
    )


def _best_display_entity(variants: list[str], exact_counts: dict[str, int]) -> str:
    """The most reliably spelled display form of one folded entity.

    Prefer proper casing and diacritics over ALL-CAPS ASCII forms, then the
    most frequent spelling, then the longest explicit form.
    """
    def quality(name: str):
        words = [word for word in name.split() if word]
        title_case = bool(words) and all(
            word[0].isupper() and (len(word) == 1 or word[1:].islower())
            for word in words
        )
        return (
            _accented_char_count(name),
            title_case,
            exact_counts.get(name, 0),
            len(name),
        )

    return max(variants, key=quality)


def _chosen_display_entities(
    title: str | None,
    source_titles: list[str] | None,
) -> list[str]:
    """One best-display phrase per folded entity the headlines support.

    Counts each full name phrase (:func:`cluster.story_phrases`) across the
    cluster title and the source headlines, folding case and diacritics so
    spelling variants of one name ("Marvel Tōkon", "MARVEL Tōkon") merge into a
    single count. Keeps every entity whose folded count is at least half of the
    highest count and that more than one headline carries, plus every entity the
    seed headline itself names (so an entity the headline mentions only once is
    still kept); the best display form (preferring proper casing and diacritics)
    survives. The result is one phrase per folded entity, in folded-name order.
    """
    folded: dict[str, int] = {}
    exact_counts: dict[str, int] = {}
    displays: dict[str, list[str]] = {}
    for candidate in [title, *(source_titles or [])]:
        if not candidate:
            continue
        for entity in cluster.story_phrases(candidate):
            exact_counts[entity] = exact_counts.get(entity, 0) + 1
            key = _fold_entity(entity)
            folded[key] = folded.get(key, 0) + 1
            displays.setdefault(key, [])
            if entity not in displays[key]:
                displays[key].append(entity)
    if not folded:
        return []
    top = max(folded.values())
    floor_kept = {
        key
        for key, count in folded.items()
        if count >= 2 and count * 2 >= top
    }
    headline_kept = (
        {_fold_entity(entity) for entity in cluster.story_phrases(title) or []}
        if title else set()
    )
    kept = floor_kept | headline_kept
    return [_best_display_entity(displays[key], exact_counts) for key in sorted(kept)]


def primary_entities(
    *,
    title: str | None = None,
    source_titles: list[str] | None = None,
    entities: list[str] | None = None,
) -> list[str]:
    """The entities that define the story's subject, with their sub-entities.

    The supported, best-display name phrases (:func:`_chosen_display_entities`,
    never a stop word such as a month, a weekday or "Year 1 DLC") are each
    expanded into themselves plus the sub-entities their connectors split them
    into (:func:`cluster.sub_entities`), so a claim that names only part of a
    long phrase ("Call of Duty" inside "Call of Duty: Modern Warfare 4") is still
    recognized as on-topic. Generic entities ("PC", "AI", "IPs") are dropped: a
    category word never makes a claim on-topic on its own. Falls back to the
    cluster's reported entities when no headline parses.
    """
    chosen = _chosen_display_entities(title, source_titles)
    if not chosen:
        chosen = [str(entity).strip() for entity in (entities or []) if str(entity).strip()]
    stop = cluster.entity_stop_list()
    chosen = [entity for entity in chosen if not cluster.is_stop_entity(entity, stop=stop)]
    return [
        entity for entity in _expand_entities(chosen)
        if not cluster.is_generic_entity(entity)
    ]


def canonical_entities(
    *,
    title: str | None = None,
    source_titles: list[str] | None = None,
    entities: list[str] | None = None,
) -> list[str]:
    """The story's canonical entities, one per concept, for SEO and hubs.

    The same supported, best-display phrases as :func:`primary_entities` but
    without the sub-entity expansion: a colon/subtitle phrase stays one canonical
    entity ("Marvel Tōkon: Fighting Souls") and its parts are aliases used only
    for matching (:func:`entity_aliases`), never listed here. Stop words are
    dropped and folded duplicates collapse, so the SEO entities list can never
    contain an alias-only entry.
    """
    chosen = _chosen_display_entities(title, source_titles)
    if not chosen:
        chosen = [str(entity).strip() for entity in (entities or []) if str(entity).strip()]
    stop = cluster.entity_stop_list()
    seen: set[str] = set()
    canonical: list[str] = []
    for entity in chosen:
        if cluster.is_stop_entity(entity, stop=stop):
            continue
        key = _fold_entity(entity)
        if key in seen:
            continue
        seen.add(key)
        canonical.append(entity)
    return sorted(canonical)


def entity_aliases(canonical: str) -> list[str]:
    """The matching aliases of one canonical entity: its subtitle/connector parts.

    "Marvel Tōkon: Fighting Souls" yields "marvel tōkon" and "fighting souls";
    "Call of Duty: Modern Warfare 4" yields "call of duty" and "modern warfare
    4". Aliases are lowercased but keep their diacritics, are never listed as
    entities themselves, and stop words or a part equal to the whole are dropped.
    """
    whole = _fold_entity(canonical)
    stop = cluster.entity_stop_list()
    aliases: list[str] = []
    for segment in re.split(r"[:]", str(canonical or "")):
        part = re.sub(r"\s+", " ", segment).strip().lower()
        if not part:
            continue
        key = _fold_entity(part)
        if key == whole or key in {_fold_entity(alias) for alias in aliases}:
            continue
        if cluster.is_stop_entity(part, stop=stop):
            continue
        aliases.append(part)
    return aliases


def _expand_entities(entities: list[str]) -> list[str]:
    """Each entity followed by the sub-entities its connectors split it into."""
    expanded: list[str] = []
    for entity in entities:
        for sub in cluster.sub_entities(entity):
            if sub and sub not in expanded:
                expanded.append(sub)
    return sorted(expanded)


#: Shortest leading run of words kept as a name when a headline phrase is long.
LEAD_NAME_MIN_WORDS = 3


def _lead_names(entities: list[str]) -> list[str]:
    """Leading names inside long headline phrases.

    A title-case headline glues its words into one long phrase ("Phantom Blade
    Zero Just Rocketed Onto Steam", "HAVN HS 360 VGPU Case"), so a claim that
    names only the game ("Phantom Blade Zero", "Havn HS 360") would never match
    it. Each phrase of four or more words also yields its leading runs of at
    least :data:`LEAD_NAME_MIN_WORDS` words, shorter than the whole phrase.
    """
    names: list[str] = []
    for entity in entities:
        words = str(entity).split()
        if len(words) <= LEAD_NAME_MIN_WORDS:
            continue
        for end in range(LEAD_NAME_MIN_WORDS, len(words)):
            lead = " ".join(words[:end])
            if lead not in entities and lead not in names:
                names.append(lead)
    return names


def _claim_on_topic(claim: dict, source: dict, entities: list[str]) -> bool:
    """True when a claim or its source headline names any entity or sub-entity.

    Either the claim's own text/value or the source article's title is enough;
    matching is case-insensitive and on whole words or phrases.
    """
    text = f"{claim.get('claim', '')} {claim.get('value', '')}"
    if any(cluster.contains_entity(text, entity) for entity in entities):
        return True
    source_title = str(source.get("title") or "")
    if source_title:
        return any(cluster.contains_entity(source_title, entity) for entity in entities)
    return False


def _source_joined_by_headline(source: dict, title: str | None) -> bool:
    """True when the source's headline is as similar to the story's as clustering requires.

    A source the cluster step joined on direct headline similarity is about the
    story by construction, whatever entities it happens to name. Only a source
    that joined through shared entities alone has to name the story's entities.
    """
    source_title = str(source.get("title") or "")
    if not title or not source_title:
        return False
    return cluster.similarity(source_title, title) >= cluster.SIMILARITY_THRESHOLD


def _official_page_of_story(source: dict, sources: list[dict]) -> bool:
    """True when an official page is about a subject the story's outlets write about.

    An official link's page is titled with the product's own name ("Vampire Party"),
    which a headline may leave out ("Vampire Survivors dev surprise launches a party
    game", 2026-12-25: all 13 claims of the game's own Steam page were dropped as
    off-topic). The page belongs to the story when that name, of at least two words,
    is in the article text of two independent owners. It only keeps the page's claims:
    the page still has to state the headline claim itself to confirm anything.
    """
    if not source.get("official_link"):
        return False
    name = _grounding_normalize(source.get("title"))
    if len(name.split()) < 2:
        return False
    owners = {
        str(other.get("owner") or "").strip().lower()
        for other in sources
        if not other.get("official_link")
        and _grounding_term_in(_grounding_normalize(other.get("text")), name)
    }
    return len(owners - {"", "?"}) >= 2


def coherence_check(
    claims: list[dict],
    sources: list[dict],
    *,
    title: str | None = None,
    entities: list[str] | None = None,
    story_id: str = "",
) -> tuple[list[dict], list[dict], list[str]]:
    """Drop claims whose claim text and source both miss the story's entities.

    Returns ``(kept, dropped, primary)``. A claim is kept when its claim text or
    value names any primary entity or sub-entity, or when the title of its source
    article does. When no primary entity can be determined the check is skipped
    and every claim is kept. When more than half of a single source's claims are
    dropped, a warning naming that source and the entities is logged.
    """
    primary = primary_entities(
        title=title,
        source_titles=[str(source.get("title") or "") for source in sources],
        entities=entities,
    )
    if not primary:
        logger.warning("story %s: no primary entity found; skipping coherence check", story_id or "?")
        return list(claims), [], []
    by_url = _sources_by_url(sources)
    match_entities = [*primary, *_lead_names(primary)]
    kept: list[dict] = []
    dropped: list[dict] = []
    totals: Counter[str] = Counter()
    dropped_by_source: Counter[str] = Counter()
    for claim in claims:
        key = _source_url_key(claim.get("source_url"))
        source = by_url.get(key) or {}
        totals[key] += 1
        if (
            _source_joined_by_headline(source, title)
            or _claim_on_topic(claim, source, match_entities)
            or _official_page_of_story(source, sources)
        ):
            kept.append(claim)
        else:
            dropped.append(claim)
            dropped_by_source[key] += 1
            logger.warning(
                "story %s: dropping off-topic claim from %s (mentions none of %s): %r",
                story_id or "?",
                claim.get("source_url"),
                primary,
                claim.get("claim"),
            )
    for key, dropped_count in dropped_by_source.items():
        total = totals.get(key, 0)
        if total and dropped_count * 2 > total:
            source = by_url.get(key) or {}
            label = str(
                source.get("source_name") or source.get("title") or key or "unknown source"
            )
            logger.warning(
                "story %s: dropped %d of %d claims from %s (%s) as off-topic; "
                "entities checked: %s",
                story_id or "?",
                dropped_count,
                total,
                label,
                key or "unknown url",
                primary,
            )
    return kept, dropped, primary


def _coherence_dropped_details(dropped: list[dict], primary: list[str]) -> list[dict]:
    """The coherence-dropped claims, each with the reason it was dropped.

    A claim is dropped off-topic when neither its own text/value nor its source
    article's title names any primary entity; the reason records the entities
    that were checked, so a saved sheet shows exactly why the claim was cut.
    """
    entities = ", ".join(primary) if primary else "the story's primary entities"
    reason = f"claim and its source headline name none of: {entities}"
    return [
        {
            "claim": claim.get("claim"),
            "source_url": claim.get("source_url"),
            "reason": reason,
        }
        for claim in dropped
    ]


def _confirmation_reason(confirmation: dict) -> str:
    """Plain-text reason for a confirmation verdict, for the saved sheet."""
    reason = str(confirmation.get("reason") or "").strip()
    if reason:
        return reason
    if confirmation.get("confirmed"):
        return "confirmed"
    return "no tier-1 source and fewer than two independent named origins"


#: How many claims of one source an unconfirmed sheet's diagnostics keep.
MAX_DIAGNOSTIC_CLAIMS_PER_SOURCE = 20


def _claims_by_source(claims: list[dict]) -> list[dict]:
    """Per-source claim labels for the unconfirmed sheet's diagnostics.

    The story's extracted claims are grouped by source URL (sorted), keeping each
    claim's text, kind and origin, capped at
    :data:`MAX_DIAGNOSTIC_CLAIMS_PER_SOURCE` per source. Claim text and labels
    only -- never the source body.
    """
    by_url: dict[str, list[dict]] = {}
    for claim in claims or []:
        key = _source_url_key(claim.get("source_url"))
        if key:
            by_url.setdefault(key, []).append(claim)
    diagnostics: list[dict] = []
    for key in sorted(by_url):
        entries = by_url[key]
        diagnostics.append(
            {
                "source_url": entries[0].get("source_url"),
                "claims": [
                    {
                        "claim": claim.get("claim"),
                        "kind": claim.get("kind"),
                        "origin": claim.get("origin"),
                    }
                    for claim in entries[:MAX_DIAGNOSTIC_CLAIMS_PER_SOURCE]
                ],
            }
        )
    return diagnostics


def _corroboration_diagnostics(
    claims: list[dict],
    central: Optional[dict],
    *,
    entities: list[str] | None = None,
) -> list[dict]:
    """Per non-central source: its best central-fact overlap and matched claim.

    The sources that already state the central fact are skipped. For every other
    source, the claim with the highest raw overlap against the central claim is
    reported with that score; ``matched_claim`` is its claim text when the
    source's claim actually corroborates the central fact (reaches the
    threshold, states no contradicting figures or dates and names an entity),
    else ``null``. Empty when there is no central claim.
    """
    if central is None:
        return []
    central_urls = {
        _source_url_key(url) for url in (central.get("source_urls") or [central.get("source_url")])
    }
    best: dict[str, tuple[float, bool, dict]] = {}
    for claim in claims or []:
        key = _source_url_key(claim.get("source_url"))
        if not key or key in central_urls:
            continue
        score = _overlap_score(claim, central)
        qualifies = corroboration_score(claim, central, entities=entities) > 0.0
        current = best.get(key)
        if current is None or score > current[0]:
            best[key] = (score, qualifies, claim)
    return [
        {
            "source_url": best[key][2].get("source_url"),
            "score": round(best[key][0], 4),
            "matched_claim": best[key][2].get("claim") if best[key][1] else None,
        }
        for key in sorted(best)
    ]


def _grounding_entry(entry: dict) -> dict:
    """One grounding-block row: the claim's text, its reason, and any anchors."""
    claim = entry.get("claim")
    row = {
        "claim": claim.get("claim") if isinstance(claim, dict) else claim,
        "reason": entry.get("reason"),
    }
    if entry.get("anchors") is not None:
        row["anchors"] = entry["anchors"]
    return row


# --- evidence by cited sentence id -------------------------------------------


def _cited_sentences(ids: object, sentences: list[str]) -> list[str]:
    """The cited sentences in id order, dropping ids that name no sentence."""
    cited: list[str] = []
    for index in _sentence_ids(ids):
        if 0 <= index < len(sentences) and sentences[index]:
            cited.append(sentences[index])
    return cited


def _span_skipped_tokens(sentence: str, tokens: list[re.Match]) -> set[int]:
    """Token indices the span search window may skip.

    A segment inside parentheses ("Fisher (via 4Gamers) said") or set off by a
    comma pair ("Jeff Fisher, the vice president of the unit, has denied") is an
    aside from the main clause, so its words never count toward the cue gap and
    a long apposition or source parenthetical cannot push the nearest cue out
    of reach. The span itself stays one verbatim stretch of the sentence, so a
    parenthetical trailing the span simply lies outside it.
    """
    regions: list[tuple[int, int]] = []
    commas: list[int] = []
    open_offsets: list[int] = []
    for offset, char in enumerate(sentence):
        if char == "(":
            open_offsets.append(offset)
        elif char == ")" and open_offsets:
            regions.append((open_offsets.pop(), offset))
        elif char == ",":
            commas.append(offset)
    regions.extend(zip(commas, commas[1:]))
    skipped: set[int] = set()
    for open_offset, close_offset in regions:
        for index, token in enumerate(tokens):
            if token.start() > open_offset and token.end() <= close_offset:
                skipped.add(index)
    return skipped


def _attribution_span(sentence: str, names: set[str]) -> str:
    """The shortest span of ``sentence`` naming the speaker next to a cue.

    The span covers one occurrence of the speaker's name plus the nearest
    attribution cue within :data:`ATTRIBUTION_SPAN_MAX_GAP_WORDS` words before
    or after it ("Rebel Wolves has announced", "According to MP1st", "CD
    Projekt chief says"), words inside parentheses or a comma-pair aside
    excluded from that count, so the words that credit the speaker become the
    claim's attribution quote verbatim. Empty when the sentence names no
    speaker or carries no cue; whether the span is affirmative is left to
    :func:`verify_evidence`.
    """
    if not sentence or not names:
        return ""
    tokens = list(re.finditer(r"[\w']+", sentence))
    if not tokens:
        return ""
    skipped = _span_skipped_tokens(sentence, tokens)
    folded = [_grounding_normalize(match.group(0)) for match in tokens]
    cues = [cue for cue in (_grounding_normalize(cue) for cue in attribution_cues()) if cue]
    longest = max((len(cue.split()) for cue in cues), default=0)
    cue_set = set(cues)
    cue_spans: list[tuple[int, int]] = []
    for start in range(len(folded)):
        for length in range(1, longest + 1):
            if " ".join(folded[start : start + length]) in cue_set:
                cue_spans.append((start, start + length - 1))
    if not cue_spans:
        return ""
    for name in sorted(names, key=len, reverse=True):
        words = name.split()
        if not words:
            continue
        size = len(words)
        for start in range(len(folded) - size + 1):
            if " ".join(folded[start : start + size]) != name:
                continue
            end = start + size - 1
            best: tuple[tuple[int, int], int, int] | None = None
            for cue_start, cue_end in cue_spans:
                if cue_start > end:
                    gap = sum(
                        1 for index in range(end + 1, cue_start) if index not in skipped
                    )
                elif cue_end < start:
                    gap = sum(
                        1 for index in range(cue_end + 1, start) if index not in skipped
                    )
                else:
                    gap = 0
                if gap > ATTRIBUTION_SPAN_MAX_GAP_WORDS:
                    continue
                # The nearest cue wins; a cue after the name ties ahead of one
                # before it ("Acme said" reads as the attribution, not "said").
                key = (gap, 0 if cue_start > end else 1)
                if best is None or key < best[0]:
                    best = (key, min(start, cue_start), max(end, cue_end))
            if best is not None:
                span = sentence[tokens[best[1]].start() : tokens[best[2]].end()]
                return span.strip().rstrip(" \t.,;:!?").strip()
    return ""


def _names_primary_entity(text: object, entities: list[str] | None) -> bool:
    """True when ``text`` names one of the story's primary entities."""
    folded = _grounding_normalize(text)
    if not folded:
        return False
    return any(
        (term := _grounding_normalize(entity)) and _grounding_term_in(folded, term)
        for entity in entities or []
    )


#: How many content words an S0-remapped body sentence must share with the
#: claim whose headline-only citation it replaces.
_REMAP_MIN_SHARED_WORDS = 3

#: How many sentences before a claim's quote sentence may still carry its
#: attribution without any other support (a different paragraph is fine).
_ATTRIBUTION_MAX_SENTENCES_BEFORE = 6
#: Shared content words an out-of-quote attribution sentence needs to count
#: as being about the claim when it sits far from the quoted sentence.
_ATTRIBUTION_MIN_SHARED_WORDS = 2


def _best_body_sentence_for(
    claim: dict, sentences: list[str], entities: list[str] | None
) -> int | None:
    """The body sentence that best supports an S0-only citation, when any.

    The headline is not a quote, so a claim citing only S0 (id 0) is remapped
    to the body sentence sharing at least :data:`_REMAP_MIN_SHARED_WORDS`
    content words with the claim's label and value that also names a primary
    entity; the earliest of the best-scoring sentences wins. ``None`` keeps
    the title citation, which verification then judges as before.
    """
    label = _grounding_normalize(
        f"{claim.get('claim', '')} {claim.get('value', '')}"
    )
    label_words = gates._content_words(label)
    if not label_words:
        return None
    best_index: int | None = None
    best_shared = 0
    for index in range(1, len(sentences)):
        sentence = sentences[index]
        if not sentence:
            continue
        shared = label_words & gates._content_words(_grounding_normalize(sentence))
        if len(shared) < _REMAP_MIN_SHARED_WORDS:
            continue
        if not _names_primary_entity(sentence, entities):
            continue
        if len(shared) > best_shared:
            best_index, best_shared = index, len(shared)
    return best_index


#: How many content words a borrowed quote must share with the claim it says:
#: the nearest body sentence after the attribution that is about the claim.
_QUOTE_BORROW_MIN_SHARED_WORDS = 3


def _quote_borrow_sentence(
    claim: dict,
    sentences: list[str],
    entities: list[str] | None,
    attribution_ids: list[int],
) -> int | None:
    """The sentence after the claim's attribution that can quote it, when any.

    A claim whose attribution is cited but whose ``quote_ids`` list is empty
    borrows the nearest following body sentence sharing at least
    :data:`_QUOTE_BORROW_MIN_SHARED_WORDS` content words with its label and
    value, or naming a primary entity the claim also names; when no following
    sentence is about the claim, the quote stays empty and verification fails
    it as quote missing.
    """
    valid = [
        index
        for index in attribution_ids
        if 0 <= index < len(sentences) and sentences[index]
    ]
    if not valid:
        return None
    label = _grounding_normalize(
        f"{claim.get('claim', '')} {claim.get('value', '')}"
    )
    label_words = gates._content_words(label)
    label_names_entity = _names_primary_entity(label, entities)
    for index in range(max(valid) + 1, len(sentences)):
        sentence = sentences[index]
        if not sentence:
            continue
        shared = label_words & gates._content_words(_grounding_normalize(sentence))
        if len(shared) >= _QUOTE_BORROW_MIN_SHARED_WORDS:
            return index
        if label_names_entity and _names_primary_entity(sentence, entities):
            return index
    return None


def _headline_claim_sentence(
    claim: dict, sentences: list[str], entities: list[str] | None
) -> int | None:
    """The body sentence behind a claim that repeats the headline and cites nothing.

    "Linux 7.4 launches with HDMI 2.1 support" was stored word for word from the title
    with no sentence id, so it failed as quote missing although the article states it
    (12 of 34 unconfirmed stories, 2026-12-26). Only a claim that restates the headline,
    with no literal quote of its own, is looked up; the sentence must hold at least half
    of the claim's content words and must not say the opposite ("has no release date").
    """
    if claim.get("quote") or claim.get("attribution_quote") or not sentences:
        return None
    value = _topic_words(claim.get("value"))
    if len(value) < 3 or len(value & _topic_words(sentences[0])) < 0.7 * len(value):
        return None
    best = _best_body_sentence_for(claim, sentences, entities)
    if best is None:
        return None
    label = gates._content_words(
        _grounding_normalize(f"{claim.get('claim', '')} {claim.get('value', '')}")
    )
    sentence = sentences[best]
    shared = label & gates._content_words(_grounding_normalize(sentence))
    if len(shared) < 0.5 * len(label):
        return None
    if re.search(r"\b(?:no|not|never|without|yet to)\b|n['\u2019]t\b", sentence, re.I):
        return None
    return best


def _credit_quote_subject(claim: dict, sentence: str) -> dict:
    """Credit a looked-up sentence to the known organization that says it, when one does.

    "NetEase has announced that ..." names its own speaker. Only a claim with no speaker,
    of a kind a company may state, is credited, and only to a name in ``data/orgs.json``
    that is the subject of an attribution cue in that same sentence.
    """
    if str(claim.get("speaker") or "").strip() or claim.get("kind") not in FIRST_PARTY_KINDS:
        return claim
    known = load_organizations() | frozenset(load_organization_aliases())
    for match in _SUBJECT_CUE_RE.finditer(sentence):
        words = match.group("origin").split()
        for start in range(len(words)):
            who = " ".join(words[start:])
            if who[:1].isupper() and _origin_key(who) in known:
                return {**claim, "speaker": who, "speaker_type": "organization", "origin": who}
    return claim


def _coreference_span_offset(subject: str) -> int | None:
    """Start offset inside ``subject`` of its coreference role phrase.

    "even though the studio" closes on the role phrase "the studio"; the offset
    is where that phrase begins, so a span can start there. The phrase starts
    at the last determiner whose remainder still corefers ("an update the
    developer" yields "the developer"), falling back to a bare trailing noun.
    """
    words = list(re.finditer(r"[\w']+", subject))
    offset = None
    for word in words:
        if _origin_key(word.group(0)) not in _COREFERENCE_LEADERS:
            continue
        if _is_coreference_phrase(subject[word.start():]):
            offset = word.start()
    if offset is not None:
        return offset
    if words and _is_coreference_phrase(subject[words[-1].start():]):
        return words[-1].start()
    return None


def _role_phrase_attribution_span(sentence: str) -> str:
    """The role-phrase subject and cue of ``sentence`` when the subject corefers.

    "even though the studio has said" names no one, but its subject is a
    coreference phrase, so the span from that phrase through its cue is kept
    as the attribution; whether the phrase stands for the claim's speaker is
    decided by the grounding rule in :func:`verify_evidence`.
    """
    for match in _SUBJECT_CUE_RE.finditer(sentence):
        origin = match.group("origin")
        offset = _coreference_span_offset(origin)
        if offset is None:
            continue
        leaders = origin[:offset]
        start = match.start("origin") + offset
        leader_key = leaders.strip()
        if leader_key:
            idx = origin.find(leader_key)
            if idx >= 0:
                start = match.start("origin") + idx
        span = sentence[start : match.end("verb")]
        span = span.strip().rstrip(" \t.,;:!?").strip()
        if span:
            return span
    return ""


def _attribution_sentence_granted(
    sentence: str,
    index: int,
    claim: dict,
    quote_ids: list[int],
    paragraphs: list[int] | None,
    names: set[str],
    entities: list[str] | None,
) -> bool:
    """True when a cited attribution sentence outside the quote credits the speaker.

    The sentence must name the claim's own speaker next to an attribution cue
    (:func:`_attribution_span`) or carry a role phrase that corefers next to
    one (:func:`_role_phrase_attribution_span`), and either sit near a quoted
    sentence -- in the same paragraph or at most
    :data:`_ATTRIBUTION_MAX_SENTENCES_BEFORE` sentences before it -- or be
    about the claim itself, sharing one of the story's primary entities with it
    or at least :data:`_ATTRIBUTION_MIN_SHARED_WORDS` content words with its
    label and value. An unrelated sentence, however well it names the speaker,
    never credits a claim.
    """
    if not (_attribution_span(sentence, names) or _role_phrase_attribution_span(sentence)):
        return False
    for quoted_id in quote_ids:
        if 0 < quoted_id - index <= _ATTRIBUTION_MAX_SENTENCES_BEFORE:
            return True
    if paragraphs:
        for quoted_id in quote_ids:
            if not 0 <= index < len(paragraphs) or not 0 <= quoted_id < len(paragraphs):
                continue
            if paragraphs[quoted_id] >= 0 and paragraphs[quoted_id] == paragraphs[index]:
                return True
    label = _grounding_normalize(
        f"{claim.get('claim', '')} {claim.get('value', '')}"
    )
    folded = _grounding_normalize(sentence)
    shared_label = gates._content_words(label) & gates._content_words(folded)
    if len(shared_label) >= _ATTRIBUTION_MIN_SHARED_WORDS:
        return True
    return _names_primary_entity(label, entities) and _names_primary_entity(
        sentence, entities
    )


def _first_attribution_span(sentences: list[str], names: set[str], speaker: str) -> str:
    """The first of ``sentences`` carrying the speaker next to a cue, or ``""``.

    The named speaker's span wins; a sentence without any of its names may
    still corefer ("the studio has said ..."), which is the role-phrase span.
    """
    for sentence in sentences:
        attribution = _attribution_span(sentence, names)
        if not attribution and speaker:
            attribution = _role_phrase_attribution_span(sentence)
        if attribution:
            return attribution
    return ""


#: Double quotation marks, straight and curly. Single quotes are left out:
#: they double as apostrophes.
_DOUBLE_QUOTE_RE = re.compile(r'["\u201c\u201d]')


def _locate_sentence(body: str, sentence: str) -> int:
    """Where ``sentence`` starts in ``body``, tolerant of collapsed whitespace; -1 if absent."""
    position = body.find(sentence)
    if position >= 0:
        return position
    words = sentence.split()
    if not words:
        return -1
    match = re.search(r"\s+".join(re.escape(word) for word in words), body)
    return match.start() if match else -1


def _is_opening_mark(body: str, index: int, line_start: int) -> bool:
    """True when the double quote at ``index`` opens a quotation.

    A curly \u201c opens and \u201d closes; a straight quote opens at the start of
    a line or after a space, colon, dash or bracket, and closes after anything
    else ('call."' closes a quotation begun earlier).
    """
    mark = body[index]
    if mark == "\u201c":
        return True
    if mark == "\u201d":
        return False
    if index <= line_start:
        return True
    return body[index - 1] in " \t(:\u2014\u2013-"


def _continued_quotation_attribution(body: str, sentence: str, names: set[str]) -> str:
    """The attribution of the quotation a sentence sits inside, on the same line.

    News copy attributes a multi-sentence quotation once: '"I get many of you
    are angry," Collum writes. "We are too. This was not a Creative Assembly
    developed game."' Every sentence inside that quotation is Collum's,
    though only the first segment names him. A cited sentence counts as inside
    a quotation when an odd number of double quotes precede it on its line;
    it then takes the attribution of the sentence just before the quotation
    opened, or the one right after it closes ('"...," Ruiz adds.'). Only the
    claim's own speaker counts, so a quotation another speaker introduced
    ('Sam Lee disagreed: "..."') never credits anyone else, and the search
    never leaves the line.
    """
    if not names or not body or not sentence:
        return ""
    position = _locate_sentence(body, sentence)
    if position < 0:
        return ""
    line_start = body.rfind("\n", 0, position) + 1
    line_end = body.find("\n", position)
    if line_end < 0:
        line_end = len(body)
    marks_before = [match.start() for match in _DOUBLE_QUOTE_RE.finditer(body, line_start, position)]
    marks_in = [
        match.start()
        for match in _DOUBLE_QUOTE_RE.finditer(body, position, min(position + len(sentence), line_end))
    ]
    if len(marks_before) % 2 == 1:
        # The sentence continues a quotation opened earlier on the line.
        opened_at = marks_before[-1]
        search_from = position
    elif len(marks_in) % 2 == 1 and _is_opening_mark(body, marks_in[0], line_start):
        # The sentence opens a quotation that runs past its end.
        opened_at = marks_in[0]
        search_from = opened_at + 1
    else:
        return ""
    # The sentence right before the quotation opened, on this line.
    before = body[line_start:opened_at].strip()
    if before:
        pieces = [piece for piece in re.split(r"(?<=[.!?:])\s+", before) if piece.strip()]
        if pieces:
            span = _attribution_span(pieces[-1], names)
            if span:
                return span
    # The text right after the quotation closes, up to the end of that sentence.
    closing = _DOUBLE_QUOTE_RE.search(body, search_from, line_end)
    if closing is not None:
        after = body[closing.end():line_end]
        end = re.search(r"[.!?](?:\s|$)", after)
        tail = after[: end.end()] if end else after
        if tail.strip():
            return _attribution_span(tail.strip(), names)
    return ""


def _preceding_quoted_sentence(
    quote_ids: list[int], sentences: list[str], paragraphs: list[int] | None
) -> str:
    """The sentence right before the claim's quote, when it shares its paragraph.

    "Here's what Fisher said:" often introduces its quote from the sentence
    before, so when the cited sentences carry no attribution the sentence
    immediately preceding the first quoted one may still name the speaker next
    to a cue -- only when both sit in the same paragraph, never across a break.
    """
    if paragraphs is None:
        return ""
    valid = [
        index for index in quote_ids if 0 <= index < len(sentences) and sentences[index]
    ]
    if not valid:
        return ""
    first = min(valid)
    index = first - 1
    if index < 0 or index >= len(paragraphs) or first >= len(paragraphs):
        return ""
    if paragraphs[index] < 0 or paragraphs[index] != paragraphs[first]:
        return ""
    return sentences[index]


def _cite_claim_evidence(
    claim: dict,
    sentences: list[str],
    *,
    aliases: dict[str, str],
    entities: list[str] | None = None,
    paragraphs: list[int] | None = None,
    body: str | None = None,
) -> dict:
    """Fill a claim's quote fields from the sentences it cites by id.

    ``quote`` joins the sentences ``quote_ids`` cites, verbatim and in order,
    clipped to :data:`MAX_QUOTE_CHARS`; ``attribution_quote`` is the shortest
    span naming the speaker next to a cue in the sentences ``attribution_ids``
    cites, falling back to the quoted sentences when no attribution sentence
    is cited (the in-sentence case: "Rebel Wolves has announced that ..."),
    and then to the sentence immediately before the quote when it shares its
    paragraph -- "Here's what Fisher said:" introduces its quote from the
    sentence before -- and to the role phrase that corefers next to the cue
    when the sentence carries none of the speaker's names ("the studio has
    said ..."). A cited attribution sentence that names no speaker of this
    claim is dropped rather than replaced by the quote: the quote itself is
    searched only when the claim cites no attribution sentence at all. A claim
    whose attribution is cited but whose ``quote_ids`` list is empty borrows
    the nearest following body sentence that is about the claim
    (:func:`_quote_borrow_sentence`); with nothing to borrow its quote stays
    empty and verification fails it as quote missing. A claim whose only
    citation is the headline (S0) is remapped to the body sentence that best
    supports it (:func:`_best_body_sentence_for`), keeping the title citation
    when no body sentence qualifies. A cited attribution sentence outside the
    claim's own quote must name the speaker next to a cue and either sit near
    the quoted sentence (same paragraph, or at most
    :data:`_ATTRIBUTION_MAX_SENTENCES_BEFORE` sentences before it) or be about
    the claim itself (shared primary entity or shared content words,
    :func:`_attribution_sentence_granted`), else no attribution is taken from
    it. A claim that cites no ids keeps its literal quotes (an older sheet),
    and ids that name no sentence are dropped.
    """
    quote_ids = _sentence_ids(claim.get("quote_ids"))
    attribution_ids = _sentence_ids(claim.get("attribution_ids"))
    if not quote_ids and not attribution_ids:
        best = _headline_claim_sentence(claim, sentences, entities)
        if best is None:
            return claim
        claim = {**claim, "quote_ids": [best], "remapped_from_title": True}
        claim = _credit_quote_subject(claim, sentences[best])
        quote_ids = [best]
    if quote_ids == [0]:
        best = _best_body_sentence_for(claim, sentences, entities)
        if best is not None:
            quote_ids = [best]
            claim = {**claim, "quote_ids": [best], "remapped_from_title": True}
    # An attributed claim citing no quote takes the nearest following sentence
    # that is about the claim, so the speaker's statement still says something.
    if not quote_ids and attribution_ids:
        borrowed = _quote_borrow_sentence(claim, sentences, entities, attribution_ids)
        if borrowed is not None:
            quote_ids = [borrowed]
            claim = {**claim, "quote_ids": [borrowed]}
    quoted = _cited_sentences(quote_ids, sentences)
    speaker = str(claim.get("speaker") or "").strip()
    speaker_type = _normalize_speaker_type(claim.get("speaker_type"))
    names = (
        _evidence_speaker_names(speaker, aliases, speaker_type=speaker_type)
        if speaker
        else set()
    )
    cited_attribution = _cited_sentences(attribution_ids, sentences)
    if cited_attribution:
        # An attribution sentence outside the claim's own quote credits the
        # speaker only when it is near or about the claim; an unrelated
        # sentence is dropped rather than replaced by the quote.
        attributed: list[str] = []
        for index in _sentence_ids(attribution_ids):
            if not 0 <= index < len(sentences) or not sentences[index]:
                continue
            sentence = sentences[index]
            if sentence in quoted or _attribution_sentence_granted(
                sentence, index, claim, quote_ids, paragraphs, names, entities
            ):
                attributed.append(sentence)
    else:
        attributed = quoted
    attribution = _first_attribution_span(attributed, names, speaker)
    if not attribution:
        preceding = _preceding_quoted_sentence(quote_ids, sentences, paragraphs)
        if preceding:
            attribution = _attribution_span(preceding, names)
    if not attribution and body and quoted and not cited_attribution:
        # A sentence inside a quotation the speaker opened earlier on the line.
        attribution = _continued_quotation_attribution(body, quoted[0], names)
    return {
        **claim,
        "quote": _clip_field(" ".join(quoted), MAX_QUOTE_CHARS),
        "attribution_quote": _clip_field(attribution, MAX_ATTRIBUTION_QUOTE_CHARS),
    }


#: "The milestone was announced by Cold Symmetry and publisher Playstack, with ...":
#: the sentence a news post uses to say who its opening line comes from.
_LEAD_NEWS_CREDIT_RE = re.compile(
    r"^(?:The|This) (?:(?:sales )?(?:milestone|figures?)|news|announcement) (?:was|were) "
    r"(?:announced|confirmed|revealed|shared) by (?P<who>[^,.;:]{2,80}?)"
    r"(?=[,.;:]| (?:in|on|via|through|during|today|yesterday|earlier|this|last)\b)"
)
#: How far into a post its opening line may sit (a repeated headline, a subtitle) and
#: how many sentences later the credit may follow.
_LEAD_NEWS_MAX_ID = 3
_LEAD_NEWS_CREDIT_WITHIN = 3


def _credit_lead_news(claim: dict, sentences: list[str], aliases: dict[str, str]) -> dict:
    """Credit an unattributed opening claim to the company the post says announced it.

    KitGuru's Mortal Shell 2 post (2026-12-24) opened with the sales figure and wrote
    "The milestone was announced by Cold Symmetry and publisher Playstack" two sentences
    later; the figure was stored with no speaker. Only a claim quoting the opening line
    with no speaker of its own is credited, and only to a name holding a known
    organization or a corporate suffix, so a leaker or an analyst never qualifies.
    """
    if str(claim.get("speaker") or "").strip():
        return claim
    if claim.get("kind") not in FIRST_PARTY_KINDS or is_absence_claim(claim):
        return claim
    # The headline claim itself, under "<known company> confirms/announces ...".
    headline = str(sentences[0] or "") if sentences else ""
    subject = re.match(rf"(?P<who>.{{2,60}}?)\s+(?:officially\s+)?{_HEADLINE_CREDIT_VERBS}\b", headline, re.I)
    if subject:
        who = subject.group("who").strip()
        known = load_organizations() | frozenset(load_organization_aliases())
        credited = _headline_attribution(claim, _normalize_evidence(headline), {_grounding_normalize(who)})
        if credited and (_origin_key(who) in known or _has_corporate_suffix(who)):
            return {
                **claim,
                "speaker": who,
                "speaker_type": "organization",
                "origin": who,
                "attribution_quote": _clip_field(headline, MAX_ATTRIBUTION_QUOTE_CHARS),
            }
    ids = _sentence_ids(claim.get("quote_ids"))
    if len(ids) != 1 or not 1 <= ids[0] <= _LEAD_NEWS_MAX_ID:
        return claim
    start = ids[0] + 1
    for sentence in sentences[start : start + _LEAD_NEWS_CREDIT_WITHIN]:
        match = _LEAD_NEWS_CREDIT_RE.match(str(sentence or "").strip())
        if not match:
            continue
        who = match.group("who").strip()
        known = load_organizations() | frozenset(load_organization_aliases())
        parts = [
            re.sub(r"^(?:the )?(?:publisher|developer|studio|maker)\s+", "", part.strip(), flags=re.I)
            for part in re.split(r"\s+and\s+", who)
        ]
        if not all(_origin_key(part) in known or _has_corporate_suffix(part) for part in parts):
            return claim
        return {
            **claim,
            "speaker": who,
            "speaker_type": "organization",
            "origin": who,
            "attribution_quote": _clip_field(match.group(0), MAX_ATTRIBUTION_QUOTE_CHARS),
        }
    return claim


def _quote_supports_claim(
    quote: object,
    claim: dict,
    entities: list[str] | None,
) -> bool:
    """True when the cited quote is about the claim it is cited for.

    A cited sentence must name one of the story's primary entities or share at
    least two content words (the publish gates' stopword list, via
    :func:`gates._content_words`) with the claim's label and value, so an id
    pointing at an unrelated sentence never becomes a claim's evidence.
    """
    text = _grounding_normalize(quote)
    if not text:
        return False
    if _names_primary_entity(quote, entities):
        return True
    label = _grounding_normalize(
        f"{claim.get('claim', '')} {claim.get('value', '')}"
    )
    shared = gates._content_words(label) & gates._content_words(str(quote or ""))
    return len(shared) >= 2


def _evidence_field(value: object, limit: int = EVIDENCE_FIELD_CHARS) -> str:
    return str(value or "").strip()[:limit]


def _evidence_for_claim(
    claim: dict,
    source: dict,
    *,
    aliases: dict[str, str],
    entities: list[str] | None,
    story_title: object = "",
    sheet_speakers: object = None,
) -> dict:
    """Verify one claim against its own source and tag the result with the URL.

    The claim's quote fields are the sentences it cited (filled in by
    :func:`_cite_claim_evidence` before anything else read them); on top of
    the verbatim checks, the cited quote must be about the claim it is cited
    for (:func:`_quote_supports_claim`), else the entry fails with that reason.
    ``sheet_speakers`` is every speaker string the sheet holds, so a short
    speaker form (a surname) credits its claim only when exactly one speaker
    in the sheet owns it.
    """
    result = verify_evidence(
        claim,
        source.get("text") or "",
        source.get("title") or "",
        source.get("source_name") or "",
        aliases=aliases,
        entities=entities,
        source_tier=source.get("tier"),
        source_owner=source.get("owner"),
        story_title=story_title,
        sheet_speakers=sheet_speakers,
    )
    if claim.get("quote") and not _quote_supports_claim(
        claim.get("quote"), claim, entities
    ):
        result["ok"] = False
        result["reason"] = "quote does not support claim"
    entry = {
        "source_url": claim.get("source_url"),
        "speaker": _evidence_field(claim.get("speaker")),
        "speaker_type": _normalize_speaker_type(claim.get("speaker_type")),
        "quote": _evidence_field(claim.get("quote")),
        "attribution_quote": _evidence_field(claim.get("attribution_quote")),
        **result,
    }
    if claim.get("remapped_from_title"):
        entry["remapped_from_title"] = True
    return entry


def _merge_evidence(group: list[dict]) -> list[dict]:
    """The evidence records of a merged fact's sources, one per source."""
    return [
        claim["evidence"]
        for claim in group
        if isinstance(claim.get("evidence"), dict)
    ]


def _evidence_summary(claims: list[dict]) -> list[dict]:
    """Per-source tally of evidence outcomes for the saved sheet.

    Counts every claim with an evidence record by its source URL, with how many
    passed, a breakdown of the failure reasons and a count of each attribution
    mode, so a sheet shows at a glance which source's claims carried verifiable
    quotes and how their speakers were credited.
    """
    rows: dict[str, dict] = {}
    for claim in claims or []:
        result = claim.get("evidence")
        if not isinstance(result, dict):
            continue
        key = _source_url_key(claim.get("source_url")) or str(claim.get("source_url") or "")
        row = rows.setdefault(
            key,
            {
                "source_url": claim.get("source_url"),
                "claims": 0,
                "ok": 0,
                "failed": 0,
                "reasons": {},
                "modes": {},
            },
        )
        row["claims"] += 1
        mode = str(result.get("attribution_mode") or "none")
        row["modes"][mode] = row["modes"].get(mode, 0) + 1
        if result.get("ok"):
            row["ok"] += 1
        else:
            row["failed"] += 1
            reason = str(result.get("reason") or "failed")
            row["reasons"][reason] = row["reasons"].get(reason, 0) + 1
    return [rows[key] for key in sorted(rows)]


def _write_unconfirmed_sheet(
    output_dir: Path,
    name: str,
    now: dt.datetime,
    confirmation: dict,
    central: Optional[dict],
    kept: list[dict],
    claims: list[dict],
    sheet_sources: list[dict],
    dropped: list[dict],
    *,
    primary: list[str] | None = None,
    canonical: list[str] | None = None,
    grounding_details: list[dict] | None = None,
    origin_downgrades: list[dict] | None = None,
    date_anchors: list[dict] | None = None,
    attribution_traces: list[dict] | None = None,
    evidence: list[dict] | None = None,
    fact_groups: dict | None = None,
    confirmation_legacy: dict | None = None,
    confirmation_evidence: dict | None = None,
) -> Optional[Path]:
    """Persist a rejected story's sheet under ``<output_dir>/unconfirmed/``.

    Unconfirmed stories are dropped from the run, but saving the sheet lets the
    owner inspect exactly what the extractor saw and why it was not confirmed.
    The sheet carries the same diagnostics as a confirmed one -- the full
    coherence block (checked, primary/canonical entities and the reason each
    dropped claim was cut), the grounding block (each ungrounded claim and its
    reason), and a plain-text ``confirmation_reason`` -- so a rejection can be
    diagnosed without rerunning the pipeline. Failures here are logged, never
    raised -- the story still raises :class:`UnconfirmedStory`.
    """
    primary = list(primary or [])
    canonical = list(canonical or [])
    payload = {
        "id": name,
        "generated_at": now.isoformat(),
        "confirmation": confirmation,
        "confirmation_reason": _confirmation_reason(confirmation),
        "central_claim": central,
        "kinds": sorted({str(claim.get("kind")) for claim in claims if claim.get("kind")}),
        "origins": list(confirmation.get("origins") or []),
        "sources": sheet_sources,
        "claims": claims,
        # Diagnostics: which source stated what, and how close each came to
        # corroborating the central fact. Present only in unconfirmed sheets
        # (the writer never sees these keys).
        "claims_by_source": _claims_by_source(kept),
        "evidence": list(evidence or []),
        "corroboration": _corroboration_diagnostics(kept, central, entities=canonical),
        "grounding": [_grounding_entry(entry) for entry in (grounding_details or [])],
        "date_anchors": list(date_anchors or []),
        "origins_downgraded": list(origin_downgrades or []),
        "attribution_trace": list(attribution_traces or []),
        "coherence": {
            "checked": bool(primary),
            "primary_entities": primary,
            "canonical_entities": canonical,
            "dropped_claims": _coherence_dropped_details(dropped, primary),
        },
    }
    if fact_groups is not None:
        payload["fact_groups"] = fact_groups
    if confirmation_legacy is not None:
        payload["confirmation_legacy"] = confirmation_legacy
    if confirmation_evidence is not None:
        payload["confirmation_evidence"] = confirmation_evidence
    directory = Path(output_dir) / "unconfirmed"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.json"
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        logger.info("story %s: wrote unconfirmed sheet -> %s", name, path)
        return path
    except OSError as exc:  # noqa: BLE001 - never block the raise on a write failure
        logger.warning("story %s: could not write unconfirmed sheet (%s)", name, exc)
        return None


def _headline_only_claim(source: dict, aliases: dict[str, str]) -> dict:
    """Build the single claim a headline-only source states in its own title.

    A source whose page and feed both held no prose (``body_status``
    ``headline_only``) still announces whatever its title says, but nothing
    around it may be trusted: the page was navigation chrome and the tiles were
    other posts' headlines. This builds that one claim in code -- no extraction
    model call -- so only the words the source itself published can enter the
    sheet.

    The claim is ``confirmed`` with a ``headline_announcement`` evidence mode
    when the title names the source's own organization as the announcer ("Acme
    announces ..."), which is the source speaking for itself; otherwise it is
    ``reported`` and carries no confirming evidence. It may only ever confirm the
    claim it states, never another source's.
    """
    title = str(source.get("title") or "").strip()
    owner = source.get("owner")
    source_name = source.get("source_name")
    names = _source_owner_names(owner, source_name, aliases)
    announces = _headline_announces_speaker(_normalize_evidence(title), names)
    return {
        "claim": title,
        "value": title,
        "source_url": source.get("link"),
        "confidence": 0.5,
        "origin": canonicalize_origin(owner or source_name, aliases),
        "affiliation": "",
        "kind": "confirmed" if announces else "reported",
        "quote": "",
        "attribution_quote": "",
        "quote_ids": [],
        "attribution_ids": [],
        "speaker": str(owner or source_name or ""),
        "speaker_type": "organization",
        "headline_only": True,
        "evidence": {
            "ok": bool(announces),
            "attribution_mode": "headline_announcement" if announces else "none",
            "reason": None if announces else "headline-only source: no body text to verify",
        },
    }


def facts(
    gathered: dict,
    *,
    id: str | None = None,
    title: str | None = None,
    entities: list[str] | None = None,
    output_dir: str | Path | None = None,
    now: dt.datetime | None = None,
    generate: Callable[..., Generation] = default_generate,
    run_state: RunState | None = None,
    max_claims_per_source: int | None = None,
    allow_single_origin_attributed: bool | None = None,
    max_sources: int | None = None,
    model_call_budget: int | None = None,
    **kwargs: Any,
) -> dict:
    """Extract claims from gathered text, enforce confirmation, save the sheet.

    Confirmation is assessed after extraction because it now depends on the
    claims' origins (who produced each claim), not just on the outlets. A story
    with no tier-1 source is not rejected before the model runs: a single source
    can still carry two independent origins. Only the claim that restates the
    seed headline (``title``) is confirmed; other claims' origins never count.

    Extraction runs once per source, so ``max_sources`` caps how many sources a
    single candidate may use (chosen by tier, then one per distinct owner, then
    by text length); ``model_call_budget`` stops extraction before it would
    exceed the run's model-call budget. Both default to ``score`` settings in
    config.yaml.
    """
    output_dir = Path(output_dir) if output_dir else DEFAULT_OUTPUT_DIR
    name = re.sub(r"[^0-9A-Za-z._-]", "-", str(id or gathered.get("id") or "unnamed"))
    now = now or dt.datetime.now(dt.timezone.utc)
    sources = gathered.get("sources") or []

    config = load_config()
    config_facts = config.get("facts") or {}
    config_max = int(config_facts.get("max_claims_per_source", MAX_CLAIMS_PER_SOURCE))
    max_claims = max_claims_per_source if max_claims_per_source is not None else config_max
    if allow_single_origin_attributed is None:
        allow_single = bool(
            config_facts.get(
                "allow_single_origin_attributed", DEFAULT_ALLOW_SINGLE_ORIGIN_ATTRIBUTED
            )
        )
    else:
        allow_single = bool(allow_single_origin_attributed)
    if max_sources is None:
        config_score = config.get("score") or {}
        try:
            max_sources = int(
                config_score.get("max_sources_per_candidate", DEFAULT_MAX_SOURCES_PER_CANDIDATE)
            )
        except (TypeError, ValueError):
            max_sources = DEFAULT_MAX_SOURCES_PER_CANDIDATE

    aliases = load_origin_aliases()
    confirmation_mode = _confirmation_mode()
    min_first_party = _min_first_party_sources()
    fingerprint = cluster.stage_fingerprint(
        name, "facts", PROMPT_VERSION, SYSTEM_INSTRUCTION, CLAIM_SCHEMA,
        _extraction_chain(), MAX_SOURCE_CHARS, MAX_FIELD_CHARS, max_claims,
        allow_single, _merge_hedge_words(), _rumor_hedge_words(), sorted(aliases.items()), _relative_time_words(),
        max_sources,
        # The grouping prompt/schema and the confirmation mode decide the sheet's
        # grouping and verdict blocks, so a change in either re-extracts.
        confirmation_mode, min_first_party, _matching_figures_enabled(),
        GROUPING_INSTRUCTION, GROUPING_SCHEMA, GROUPING_LABEL_CHARS,
    )
    path = output_dir / f"{name}.json"
    if cluster.stored_fingerprint(path) == fingerprint:
        payload = json.loads(path.read_text(encoding="utf-8"))
        logger.info("facts reused cached sheet %s (fingerprint match)", path)
        return payload

    selected_sources = _select_sources(sources, max_sources)
    # A headline-only source (page and feed both held no prose) never reaches the
    # extraction model: the words around it are navigation chrome and other
    # posts' tile headlines. It contributes exactly the one claim its own title
    # states, built in code below.
    headline_only_sources = [
        source
        for source in selected_sources
        if str(source.get("body_status") or "") == "headline_only"
    ]
    extractable_sources = [
        source
        for source in selected_sources
        if str(source.get("body_status") or "") != "headline_only"
    ]
    extracted: list[dict] = []
    generation = None
    # The families that served extraction, so the grouping call can prefer a
    # different family (the grouper must not simply agree with the extractor).
    extractor_families: set[str] = set()
    # True when the model-call budget stopped extraction before every selected
    # source was read, so a later "unconfirmed" verdict reflects the budget
    # rather than the story's coverage.
    budget_truncated = False
    for position, source in enumerate(extractable_sources):
        text = str(source.get("text") or "")
        if not text.strip():
            logger.info("story %s: source %s has no text; nothing to extract", name, source.get("link"))
            continue
        if (
            run_state is not None
            and model_call_budget is not None
            and run_state.calls >= model_call_budget
        ):
            budget_truncated = position < len(extractable_sources)
            logger.warning(
                "story %s: model-call budget of %d reached; skipping remaining sources",
                name, model_call_budget,
            )
            break
        generation = extract_claims(
            name, source, max_claims=max_claims, generate=generate, run_state=run_state, **kwargs
        )
        extractor_families.add(str(generation.family))
        # The extraction call's own URL is authoritative: the model is asked to
        # echo it, but a misspelled or truncated URL must never reach the sheet.
        part = validate_claims(generation.value, source_url=source.get("link"))

        # The model cites evidence by numbered sentence; the cited words
        # become the claim's own verbatim quote and attribution here, before
        # origin resolution and merging read those fields. Ids that name no
        # sentence are dropped, and a claim citing nothing keeps whatever
        # literal quote an older payload gave it.
        sentences = _numbered_sentences(text, source.get("title"))
        paragraphs = _sentence_paragraphs(text, sentences)
        part = [
            _cite_claim_evidence(
                item, sentences, aliases=aliases, entities=entities, paragraphs=paragraphs,
                body=str(text or "")[:MAX_SOURCE_CHARS],
            )
            for item in part
        ]
        part = [_credit_lead_news(item, sentences, aliases) for item in part]
        # A claim whose cited sentence is hedged ("seemingly", "reportedly")
        # but whose value is not becomes a rumor before origins and merging
        # read its kind.
        part = [apply_rumor_hedge(item) for item in part]
        demoted = [item["hedge_lost"] for item in part if item.get("hedge_lost")]
        if demoted:
            logger.info(
                "story %s: %d claim(s) from %s demoted to rumor (hedge dropped from value: %s)",
                name, len(demoted), source.get("link"), ", ".join(sorted(set(demoted))),
            )
        # A claim that describes a rumor ("discontinuation rumors": "it is being
        # discontinued") is a rumor, whatever kind the extractor gave it.
        before = [str(item.get("kind")) for item in part]
        part = [apply_rumor_label(item) for item in part]
        labelled = sum(
            1 for old_kind, item in zip(before, part)
            if old_kind != "rumor" and item.get("kind") == "rumor" and not item.get("hedge_lost")
        )
        if labelled:
            logger.info(
                "story %s: %d claim(s) from %s demoted to rumor (the claim describes a rumor)",
                name, labelled, source.get("link"),
            )

        if len(part) > max_claims:
            logger.warning(
                "story %s: source %s returned %d claim(s), keeping the first %d",
                name, source.get("link"), len(part), max_claims,
            )
            part = part[:max_claims]
        logger.info("story %s: source %s extracted %d claim(s)", name, source.get("link"), len(part))
        if len(text) > WARN_LOW_SOURCE_CHARS and len(part) < WARN_MIN_CLAIMS:
            logger.warning(
                "story %s: source %s has %d chars but yielded only %d claim(s); "
                "most of what it says may be missing",
                name, source.get("link"), len(text), len(part),
            )
        extracted.extend(part)
    if generation is None and not headline_only_sources:
        raise FactsError(f"story {name}: none of the sources had extractable text")
    if headline_only_sources:
        logger.info(
            "story %s: %d headline-only source(s) contribute one title claim each",
            name, len(headline_only_sources),
        )

    kept, dropped, primary = coherence_check(
        extracted,
        sources,
        title=title,
        entities=entities,
        story_id=name,
    )
    if dropped:
        logger.warning("story %s: dropped %d off-topic claim(s) from off-topic sources", name, len(dropped))

    # A claim's value must stay inside its own source text: figures, names and
    # absolute qualifiers the source never states are dropped before merging.
    kept, ungrounded_details = ground_claims_details(kept, sources, story_id=name)
    ungrounded = [entry["claim"] for entry in ungrounded_details]
    if ungrounded:
        logger.warning("story %s: dropped %d ungrounded claim(s)", name, len(ungrounded))

    # Relative-time values are converted to absolute dates using each source's
    # anchor (its URL date, else the feed date); a relative claim with no date to
    # convert from is dropped, and a source whose two anchors differ by more than
    # a day is too ambiguous to date from at all.
    kept, _relative_dropped, date_anchors, ambiguous_details = _absolutize_claims(
        kept, sources, story_id=name
    )
    # The sheet's grounding block lists every claim cut for going beyond its
    # source, including relative-time claims dropped for an ambiguous date.
    grounding_details = list(ungrounded_details) + list(ambiguous_details)

    # One canonical entity per concept, for SEO and hub pages; the flat
    # primary-entity set is the matching surface used by the coherence check.
    # Computed before origins so a game or character named as an origin is
    # recognized as the story's subject, not a speaker.
    canonical = canonical_entities(
        title=title,
        source_titles=[str(source.get("title") or "") for source in sources],
        entities=entities,
    )

    # Origins are canonicalized and verified against each claim's own source
    # text before anything is counted or stored; a product/title is not an origin.
    origin_downgrades: list[dict] = []
    attribution_traces: list[dict] = []
    kept = resolve_claim_origins(
        kept,
        sources,
        aliases=aliases,
        story_id=name,
        entities=canonical,
        downgrades=origin_downgrades,
        attribution_traces=attribution_traces,
    )

    # A headline-only source contributes exactly the claim its own title states.
    # It is built here, after grounding, coherence and origin resolution, so the
    # title's words are never dropped for being absent from a body that never
    # existed and its origin (the source's own owner) is never downgraded against
    # that empty text. It still merges with any same-fact claim from a source
    # with a body.
    headline_claims = [
        _headline_only_claim(source, aliases) for source in headline_only_sources
    ]
    if headline_claims:
        kept = kept + headline_claims

    # Evidence diagnostics: each claim's stored quote and attribution are checked
    # verbatim against its own source text, and its speaker must be grounded,
    # non-anonymous and not a product or the outlet itself. This is recorded on
    # the claim (tagged with its source URL) and tallied per source below; it is
    # a diagnostic only and does not affect confirmation yet. A headline-only
    # claim already carries its own evidence (there is no text to check it
    # against), so it is left as built.
    sources_by_url = _sources_by_url(sources)
    sheet_speakers = {
        speaker
        for speaker in (str(claim.get("speaker") or "").strip() for claim in kept)
        if speaker
    }
    for claim in kept:
        if claim.get("headline_only"):
            continue
        source = sources_by_url.get(_source_url_key(claim.get("source_url"))) or {}
        claim["evidence"] = _evidence_for_claim(
            claim,
            source,
            aliases=aliases,
            entities=canonical,
            story_title=title,
            sheet_speakers=sheet_speakers,
        )
    # A claim credited to a verified speaker keeps only what that speaker said,
    # before claims merge or are grouped: "not dead, says Nvidia, but it has
    # vanished from the marketplace" must group with Nvidia's other statements,
    # not with the outlet's marketplace observation.
    trimmed = sum(1 for claim in kept if trim_unattributed_clause(claim, aliases=aliases))
    if trimmed:
        logger.info(
            "story %s: %d claim value(s) trimmed to the clause their speaker said", name, trimmed
        )
    evidence_summary = _evidence_summary(kept)

    # A demoted rumor whose subject the sheet confirms is a true report: the
    # speculation happened and the event is no longer in doubt. Restore it so the
    # writer does not file a confirmed story's context under "What is unconfirmed".
    kept, restored_rumors = restore_confirmed_rumors(kept, entities=canonical)
    if restored_rumors:
        logger.info(
            "story %s: %d rumor claim(s) restored to reported (the speculated event is confirmed)",
            name, restored_rumors,
        )

    tier1_present = any(int(source.get("tier") or 0) == 1 for source in sources)

    # Same facts merge before the central claim is picked: claims from different
    # sources whose values state no contradicting figure or date, that share a
    # primary entity and overlapping content words, and whose labels agree on
    # their dates and numbers. The merged central claim of a cluster with a
    # tier-1 source takes that source's own wording.
    groups = _claim_groups(kept, entities=canonical)
    preferred_central = _preferred_central_index(
        groups, sources, title, canonical=canonical
    )
    if preferred_central is not None:
        prefer_index, prefer_url = preferred_central
        claims = [
            _merge_group(group, prefer_url=prefer_url)
            if index == prefer_index
            else _merge_group(group)
            for index, group in enumerate(groups)
        ]
        central = claims[prefer_index]
    else:
        claims = [_merge_group(group) for group in groups]
        central = central_claim(claims, title=title)

    # The cluster seed headline (the cluster title) is restated by one claim;
    # mark that claim central and confirm only it, so origins supporting any
    # other claim never confirm the story.
    for claim in claims:
        claim["central"] = claim is central
    central_group = groups[claims.index(central)] if central is not None else None
    if title and central is None:
        logger.warning(
            "story %s: no extracted claim overlaps the seed headline %r; "
            "confirmation falls back to all claims",
            name, title,
        )

    # One grouping call tells which outlets restated one fact. It runs in the
    # shadow/evidence modes only (legacy decides from origins alone) and always
    # after extraction, on the pre-merge claims, so each source's own claim stays
    # its own member and counts its own owner. Failure here never fails the
    # story: the record keeps the reason and every claim stands alone.
    grouping: dict | None = None
    if confirmation_mode != "legacy":
        grouping = group_facts(
            kept,
            sources,
            generate=generate,
            run_state=run_state,
            model_call_budget=model_call_budget,
            exclude_families=extractor_families,
            entities=canonical,
        )

    # Other sources whose own wording restates the central fact corroborate it:
    # their claim is recorded as a corroborated version of the central claim
    # (keeping its own value, origin and kind) and counts as that source stating
    # the central fact. Corroboration is additive -- the claim stays its own
    # merged entry in ``claims``. A claim contradicting the central fact's
    # figures or dates, or reaching too little shared wording, never corroborates.
    corroborating = (
        corroborating_claims(
            kept,
            central,
            exclude=central_group,
            entities=canonical,
        )
        if central is not None
        else []
    )
    if corroborating:
        central.setdefault("versions", []).extend(
            {
                "source_url": claim.get("source_url"),
                "value": str(claim.get("value")),
                "origin": str(claim.get("origin") or UNSTATED_ORIGIN),
                "kind": str(claim.get("kind")),
                "corroborated": True,
            }
            for _score, claim in corroborating
        )

    # Confirmation uses the pre-merge claims of the central fact only: it is
    # about who produced that claim, so three outlets repeating one origin still
    # collapse to one origin, two origins from the same article never count as
    # two, and other claims' origins never count. Corroborating claims are the
    # exception: they explicitly restate the central fact, so their origins count.
    legacy_confirmation = confirmation_from_sources(
        sources,
        claims=central_group if central_group is not None else kept,
        merged=central,
        allow_single_origin_attributed=allow_single,
        aliases=aliases,
        entities=canonical,
        corroborating=[claim for _score, claim in corroborating],
    )
    # A tier-1 source that only mentions the topic in passing does not confirm
    # the story: it is the headline's fact the story must establish, not any
    # tier-1 sentence. Two outlets' agreement never stands in for it.
    if tier1_present and title and preferred_central is None:
        legacy_confirmation = dict(legacy_confirmation)
        legacy_confirmation.update(
            confirmed=False,
            rule="unconfirmed",
            reason="tier-1 source does not state the headline claim",
        )
    tier1_confirms = (
        bool(legacy_confirmation["confirmed"])
        and legacy_confirmation["rule"] == "tier1"
    )

    # The evidence verdict judges the same central fact from the evidence stored
    # on the central group's claims: its verdict is what the sheet carries in the
    # evidence mode, and is stored beside the legacy verdict in the shadow mode.
    evidence_conf = None
    if confirmation_mode != "legacy" and grouping is not None:
        single_origin_on, single_origin_owners = _single_origin_settings()
        evidence_conf = evidence_confirmation(
            evidence_central_claims(grouping, central_group),
            sources_by_url,
            tier1_confirms=tier1_confirms,
            aliases=aliases,
            min_first_party=min_first_party,
            allow_single_origin=single_origin_on,
            min_single_origin_owners=single_origin_owners,
        )

    # A headline with two halves can make the half no other outlet states the central claim.
    # A story that would stay unconfirmed is judged once more on the best-corroborated claim
    # that still shares the headline, over the group the same grouping call gave it. This
    # adds no model call, and a story that confirms on its headline claim never gets here.
    if (
        evidence_conf is not None
        and confirmation_mode == "evidence"
        and not evidence_conf.get("confirmed")
        and central is not None
    ):
        alternative = alternative_central(claims, title, central)
        if alternative is not None:
            alternative_conf = evidence_confirmation(
                evidence_central_claims(grouping, groups[claims.index(alternative)]),
                sources_by_url,
                tier1_confirms=tier1_confirms,
                aliases=aliases,
                min_first_party=min_first_party,
                allow_single_origin=single_origin_on,
                min_single_origin_owners=single_origin_owners,
            )
            if alternative_conf.get("confirmed"):
                logger.info(
                    "story %s: confirmed on an alternative central claim %r (the headline claim %r was not)",
                    name, alternative.get("claim"), central.get("claim"),
                )
                alternative_conf["alternative_central"] = True
                central, central_group, evidence_conf = alternative, groups[claims.index(alternative)], alternative_conf
                for claim in claims:
                    claim["central"] = claim is central

    # The grouping call can leave the central claim alone in its group while
    # another outlet's verified claim states the same fact. A story that would
    # stay unconfirmed gets one narrower question: which verified claims from
    # other owners restate the central fact? Those join the central group and
    # the same evidence rules judge it again; nothing else changes.
    restatement = None
    restatement_enabled, restatement_limit = _central_restatement_settings()
    if (
        evidence_conf is not None
        and confirmation_mode == "evidence"
        and not evidence_conf.get("confirmed")
        and central is not None
        and restatement_enabled
    ):
        central_members = evidence_central_claims(grouping, central_group)
        restatement = central_restatements(
            kept,
            central,
            central_members,
            sources,
            sources_by_url,
            generate=generate,
            run_state=run_state,
            model_call_budget=model_call_budget,
            exclude_families=extractor_families,
            max_candidates=restatement_limit,
        )
        if restatement["asked"]:
            logger.info(
                "story %s: central restatement check asked %d candidate(s), accepted %d%s",
                name,
                len(restatement["asked"]),
                len(restatement["accepted"]),
                f" ({restatement['failed']})" if restatement["failed"] else "",
            )
        for cid in restatement["asked"]:
            logger.info(
                "story %s: restatement candidate %s %s: %s",
                name, cid, "ACCEPTED" if cid in restatement["accepted"] else "declined",
                restatement["labels"].get(cid, ""),
            )
        if restatement["claims"]:
            evidence_conf = evidence_confirmation(
                list(central_members) + list(restatement["claims"]),
                sources_by_url,
                tier1_confirms=tier1_confirms,
                aliases=aliases,
                min_first_party=min_first_party,
                allow_single_origin=single_origin_on,
                min_single_origin_owners=single_origin_owners,
            )
            evidence_conf["restatements"] = list(restatement["accepted"])

    # Last, and only for a story every rule above left unconfirmed: two owners stating the
    # same date, price or count for the central fact in plain words.
    if (
        evidence_conf is not None
        and confirmation_mode == "evidence"
        and not evidence_conf.get("confirmed")
        and central is not None
        and not (tier1_present and preferred_central is None)
        and _matching_figures_enabled()
    ):
        members = list(evidence_central_claims(grouping, central_group))
        members += list(restatement["claims"]) if restatement is not None else []
        members += [claim for _score, claim in corroborating if claim not in members]
        matching = matching_figures_confirmation(
            members, central, sources_by_url, title=title, entities=canonical, others=kept
        )
        if matching is not None:
            evidence_conf = {
                **evidence_conf,
                "confirmed": True,
                "rule": "matching-figures",
                "reason": (
                    f"{' and '.join(matching['outlets'])} each state the same "
                    f"{', '.join(matching['figures'])} for the central fact"
                ),
                "matching_figures": matching,
            }
            logger.info("story %s: confirmed by matching figures %s", name, matching)

    # legacy keeps deciding in legacy and shadow; evidence decides in evidence.
    confirmation = evidence_conf if confirmation_mode == "evidence" else legacy_confirmation
    confirmation_legacy = None
    confirmation_evidence = None
    if confirmation_mode == "shadow":
        confirmation_legacy = legacy_confirmation
        confirmation_evidence = evidence_conf
        logger.info(
            "story %s: confirmation legacy=%s(%s) evidence=%s(%s)%s",
            name,
            legacy_confirmation.get("rule"),
            legacy_confirmation.get("confirmed"),
            (evidence_conf or {}).get("rule"),
            (evidence_conf or {}).get("confirmed"),
            " DISAGREE"
            if evidence_conf is not None
            and evidence_conf.get("confirmed") != legacy_confirmation.get("confirmed")
            else "",
        )
    fact_groups = fact_groups_sheet(grouping) if grouping is not None else None
    if fact_groups is not None and restatement is not None and restatement["asked"]:
        fact_groups["central_restatements"] = {
            "asked": list(restatement["asked"]),
            "accepted": list(restatement["accepted"]),
            "failed": restatement["failed"],
            "central": _clip_field(f"{central.get('claim', '')} | {central.get('value', '')}", 110),
            "labels": dict(restatement["labels"]),
        }

    # Only sources that contributed at least one claim are listed in the sheet;
    # a source that yielded no claim is never cited by the article.
    claimed_urls = {_source_url_key(url) for claim in claims for url in claim["source_urls"]}
    sheet_sources = [
        {
            key: source.get(key)
            for key in ("source_name", "link", "title", "tier", "owner", "region")
        }
        for source in sources
        if _source_url_key(source.get("link")) in claimed_urls
    ]

    if not confirmation["confirmed"]:
        message = (
            f"story {name}: needs one tier-1 source stating the headline claim "
            f"or two independent origins supporting it; got {confirmation}"
        )
        logger.warning("%s", message)
        _write_unconfirmed_sheet(
            output_dir, name, now, confirmation, central, kept, claims, sheet_sources, dropped,
            primary=primary, canonical=canonical, grounding_details=grounding_details,
            origin_downgrades=origin_downgrades, date_anchors=date_anchors,
            attribution_traces=attribution_traces, evidence=evidence_summary,
            fact_groups=fact_groups,
            confirmation_legacy=confirmation_legacy,
            confirmation_evidence=confirmation_evidence,
        )
        raise UnconfirmedStory(message, budget_truncated=budget_truncated)

    payload = {
        "id": name,
        "generated_at": now.isoformat(),
        "confirmation": confirmation,
        "confirmation_reason": _confirmation_reason(confirmation),
        "sources": sheet_sources,
        "claims": claims,
        "evidence": evidence_summary,
        "grounding": [_grounding_entry(entry) for entry in grounding_details],
        "date_anchors": date_anchors,
        "origins_downgraded": origin_downgrades,
        "attribution_trace": attribution_traces,
        "coherence": {
            "checked": bool(primary),
            "primary_entities": primary,
            "canonical_entities": canonical,
            "dropped_claims": _coherence_dropped_details(dropped, primary),
        },
        "extractor": (
            {
                "provider": generation.provider,
                "model": generation.model,
                "family": generation.family,
            }
            if generation is not None
            else None
        ),
        "fingerprint": {"format": cluster.FINGERPRINT_FORMAT, "value": fingerprint},
    }
    if fact_groups is not None:
        payload["fact_groups"] = fact_groups
    if confirmation_legacy is not None:
        payload["confirmation_legacy"] = confirmation_legacy
    if confirmation_evidence is not None:
        payload["confirmation_evidence"] = confirmation_evidence
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    logger.info(
        "facts complete: %d claim(s), %d source(s) -> %s",
        len(claims), len(sheet_sources), path,
    )
    return payload


__all__ = [
    "ALLOWED_KINDS",
    "CLAIM_SCHEMA",
    "CONFIRMING_KINDS",
    "CONFIRMATION_MODES",
    "DEFAULT_CONFIRMATION_MODE",
    "DEFAULT_ORIGIN_ALIASES_PATH",
    "DEFAULT_ORGS_PATH",
    "DEFAULT_RELATIVE_TIME_WORDS",
    "FIRST_PARTY_KINDS",
    "GROUPING_INSTRUCTION",
    "GROUPING_LABEL_CHARS",
    "GROUPING_SCHEMA",
    "HEDGE_WORDS",
    "apply_rumor_hedge",
    "KIND_STRENGTH",
    "MAX_ATTRIBUTION_QUOTE_CHARS",
    "MAX_FIELD_CHARS",
    "MAX_CLAIMS_PER_SOURCE",
    "MAX_QUOTE_CHARS",
    "PROMPT_VERSION",
    "SPEAKER_TYPES",
    "UNSTATED_ORIGIN",
    "FactsError",
    "UnconfirmedStory",
    "absolutize_relative_time",
    "apply_group_guards",
    "build_grouping_prompt",
    "build_prompt",
    "canonicalize_origin",
    "central_claim",
    "coherence_check",
    "canonical_entities",
    "entity_aliases",
    "evidence_confirmation",
    "extract_claims",
    "fact_groups_sheet",
    "group_facts",
    "group_reason",
    "grouping_items",
    "ground_claims",
    "ground_claims_details",
    "grounding_failure",
    "load_origin_aliases",
    "load_organizations",
    "merge_claims",
    "parse_groups",
    "primary_entities",
    "resolve_claim_origins",
    "validate_claims",
    "verify_evidence",
    "confirmation_from_sources",
    "facts",
]