"""Verifier stage: no article passes without independent verification.

Two independent checks must both pass, and the whole stage runs behind the
family guard from PLAN.md principle 4:

1. **Model check.** The ``verifier`` role (a different model family than the
   writer) receives the article and the facts sheet (claims numbered F1, F2, ...)
   and must return JSON saying, for every factual clause, which sheet claim(s)
   support it (``fact_ids``), whether it asserts anything the facts do not
   (``exceeds_facts``), how it matches (``match``: ``exact``, ``paraphrase``,
   ``partial`` or ``none`` -- informational) and, when it exceeds the facts, a
   short ``difference`` note naming that excess. A clause is a pass only when
   its ``match`` is not ``none``, its ``exceeds_facts`` is false, and it cites
   the supporting fact id(s). ``match`` no longer decides alone: a ``partial``
   match whose ``exceeds_facts`` is false merely states less than its fact and
   passes (recorded in the report's ``notes`` so it stays visible), while
   ``exceeds_facts`` true -- a dropped hedge, an added reason, number or label
   -- is unsupported even on an ``exact`` match. A clause resting on a
   ``statement`` fact whose speaker the clause does not name, and a
   relative-time word outside a quoted name, are still unsupported. A verdict
   written before ``exceeds_facts`` existed (a stored report) falls back to the
   previous rule: ``exact`` or ``paraphrase`` with an empty ``difference``. The
   same reply also lists any unsupported claim, any rumor
   stated as fact, any region-specific price or availability missing from the
   sheet, any cost described as something the player receives, any label the
   article invents, and any category claim the sheet does not state. Missing,
   malformed, schema-invalid or truncated output is a FAIL, never a pass.

   ``generate`` is called *without* a ``json_schema`` on purpose: with one, a
   parse error inside the provider layer becomes ``ProviderError`` retries and
   finally ``SkipRun`` (a skipped run), which would let malformed verifier
   output stop the pipeline instead of failing it. Parsing here keeps a parse
   error a hard FAIL. A ``finish_reason`` of ``"length"`` (truncated JSON) is
   never parsed; the provider retries once with a larger budget, and if it is
   still truncated the next verifier in the chain is tried. When every verifier
   fails the run is skipped (no verdict, so the breaker is not counted).

2. **Code check (independent of the model).** Every number, price, percentage,
   date, time, version and spec value in the article body must appear in the
   facts sheet after normalization (``1,299`` = ``1299``, ``$1.3k`` = ``1300``,
   dates in any of several formats). A small, explicit config whitelist covers
   harmless numbers (list markers, a calendar year in a heading).

3. **Family guard.** The verifier call goes through the guard in
   :func:`providers.generate`: no recorded writer family raises
   :class:`MissingWriterFamilyError` without calling a provider, and no
   different-family model raises :class:`SkipRun`. Mock providers bypass the
   missing-state error only in tests and ``--dry-run``.

Any failure means the article must not be published. The result is written to
``data/reports/verify-<id>.json``; every failed report also saves the provider's
raw response, ``finish_reason`` and token usage, and a distinct
``failure_reason``: ``verifier_output_invalid`` (the model produced no usable
verdict) or ``article_rejected`` (the verdict was valid but the article failed).
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

import yaml

import facts as facts_module
import gather
import gates
from providers import (
    PROJECT_ROOT,
    Generation,
    RunState,
    generate as default_generate,
)
from json_schema import schema_errors

DEFAULT_CONFIG_PATH = Path(__file__).resolve().with_name("config.yaml")
DEFAULT_REPORT_DIR = PROJECT_ROOT / "data" / "reports"
DEFAULT_LIST_MARKERS = r"^\s*(?:[-*+]|\d{1,3}[.)])\s+"

logger = logging.getLogger("gamersxpress.pipeline.verify")

VERIFIER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "clauses": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "clause": {"type": "string"},
                    "fact_ids": {"type": "array", "items": {"type": "string"}},
                    "match": {
                        "type": "string",
                        "enum": ["exact", "paraphrase", "partial", "none"],
                    },
                    "exceeds_facts": {"type": "boolean"},
                    "difference": {"type": "string"},
                },
                "required": ["clause", "fact_ids", "match", "exceeds_facts", "difference"],
                "additionalProperties": False,
            },
        },
        "unsupported_claims": {"type": "array", "items": {"type": "string"}},
        "rumors_stated_as_fact": {"type": "array", "items": {"type": "string"}},
        "unsupported_regional": {"type": "array", "items": {"type": "string"}},
        "costs_described_as_received": {"type": "array", "items": {"type": "string"}},
        "invented_labels": {"type": "array", "items": {"type": "string"}},
        "category_claims": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "clauses",
        "unsupported_claims",
        "rumors_stated_as_fact",
        "unsupported_regional",
        "costs_described_as_received",
        "invented_labels",
        "category_claims",
    ],
    "additionalProperties": False,
}

#: Relative-time words a clause may never rely on (PLAN.md: write calendar
#: dates, never words that expire). A clause that still uses one is unsupported
#: no matter what the model says, unless the word is inside a quoted name.
DEFAULT_RELATIVE_TIME_WORDS: tuple[str, ...] = (
    "today", "now", "currently", "tonight", "this week", "yesterday",
    "tomorrow", "recently", "soon",
)

#: Comparison terms for the numeric performance/marketing rule. A sentence is a
#: performance or marketing claim only when a number sits within three tokens of
#: one of these terms, or when one of them is followed by "than" and the sentence
#: has a number ("46 percent faster than Steam"). Such a sentence must carry an
#: attribution cue naming a source in the same sentence, or it is unsupported
#: ("unattributed performance claim"). Overridable via
#: ``verify.company_claim_terms`` in config.yaml. Bare qualifiers ("up to",
#: "most", "best", "record") are deliberately absent, so plain facts (dates,
#: prices, version numbers, counts) are never flagged.
DEFAULT_COMPANY_CLAIM_TERMS: tuple[str, ...] = (
    "faster", "slower", "smoother", "higher", "lower", "smaller", "larger",
    "more efficient", "improves", "improvement", "boosts", "reduces",
    "increase", "decrease",
)

#: A bare multiplier counts as a numeric performance claim on its own
#: ("2x the frame rate", "3 times the load speed"). "times" is only a multiplier
#: when a number precedes it, so an outlet name ("The New York Times") never
#: matches.
_MULTIPLIER_RE = re.compile(r"\b\d[\d.,]*(?:\s*[x\u00d7]|\s+times)\b", re.I)

#: How often something was viewed or played is a count, not a multiplier ("viewed more than 830,000 times").
_EVENT_COUNT_RE = re.compile(
    r"\b(?:viewed|watched|downloaded|installed|played|streamed|shared|liked|reposted|visited|wishlisted)"
    r"(?:\s+(?:more|less|fewer|than|over|about|around|nearly|almost|roughly|some|at|least)){0,3}"
    r"\s+\d[\d.,]*(?:\s+(?:thousand|million|billion))?\s+times\b(?!\s+(?:the|as|more|less|faster|higher|better)\b)",
    re.I,
)

#: Tokens within this many positions of a comparison term count as numeric
#: performance claims.
_COMPANY_CLAIM_DISTANCE = 3

#: Verbs that attribute a claim when the sentence also names a source before
#: them ("Epic says", "Digital Foundry measured").
_CLAIM_CUE_VERBS = (
    "says", "said", "claims", "claimed", "announced", "reports", "reported",
    "measured", "tested", "found", "estimates",
)
#: Lead phrases that attribute a claim when a capitalized name follows.
_CLAIM_CUE_LEADS = ("according to", "in a statement", "in a blog post")
#: A capitalized name (up to four words) before a cue verb or after a lead.
_CAP_NAME = r"[A-Z][\w'’&.\-]*(?:\s+[A-Z][\w'’&.\-]*){0,3}"
_CLAIM_CUE_RE = re.compile(
    rf"\b{_CAP_NAME}\s+(?i:"
    + "|".join(sorted(_CLAIM_CUE_VERBS, key=len, reverse=True))
    + r")\b"
)
_CLAIM_LEAD_RE = re.compile(
    rf"\b(?i:{'|'.join(sorted(_CLAIM_CUE_LEADS, key=len, reverse=True))})\b"
    rf"[^.!?]{{0,20}}?[A-Z][\w'’&.\-]*"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")

#: A quoted span (straight or curly double quotes) is a name, not reader text;
#: relative-time words inside it are ignored.
_QUOTED_SPAN_RE = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d')

#: "as soon as" is a conjunction meaning "when" ("as soon as the stock sells
#: out"), not a claim about time, so its "soon" never counts as a relative-time
#: word. A plain "soon" ("the console launches soon") still does.
_CONJUNCTION_SPAN_RE = re.compile(r"(?<!\w)as soon as(?!\w)")

#: Markdown block boundaries: a blank line, or a line that starts a heading or a
#: list item. A sentence never runs across one; without this a heading and a
#: list glued themselves onto the sentence before them (run 45701430556 judged a
#: price list by the "As soon as" sentence above its heading).
_BLOCK_BREAK_RE = re.compile(r"\n[ \t]*\n|\n(?=[ \t]*(?:#{1,6}[ \t]|[-*+][ \t]|\d+[.)][ \t]))")


SYSTEM_INSTRUCTION = (
    "You are an independent fact checker. You receive a news article and the "
    "verified facts sheet it was written from. Each fact in the sheet is "
    "numbered F1, F2, ... and you must cite those ids. The article passes only "
    "if every factual clause is fully supported by the sheet.\n"
    "Split each factual sentence into its clauses (every separate claim it "
    "makes). A sentence with one supported part and one unsupported part must "
    "be split so the unsupported clause is flagged on its own: \"deploy with "
    "vehicles or cash\" is two clauses, \"deploy with vehicles\" and \"deploy "
    "with cash\".\n"
    "A clause is supported when one fact, or a short list of facts that each "
    "state a distinct part of it, states everything the clause asserts: who "
    "said or did it (the speaker, the outlet, or the fact's attribution), "
    "qualifier and hedge words (could, may, expected, first, only, full, "
    "reportedly), the time or date, numbers, and the relationship between the "
    "ideas. Before judging that a clause adds a date, number, name or label, "
    "check every numbered fact: when any fact in the sheet states that detail "
    "about the same event, the clause does not add it, and you must cite every "
    "fact that supports it in \"fact_ids\" (two facts that state the same event "
    "are not a merged claim).\n"
    "Say what the clause does beyond its facts in \"exceeds_facts\" and "
    "how close it is in \"match\" (informational only).\n"
    "\"exceeds_facts\" is a required boolean. Set it true only when the clause "
    "asserts something the cited facts do not assert, including dropping a "
    "hedge, attribution, scope, condition or qualifier so that the clause "
    "claims more certainty or breadth than the fact (for example dropping "
    "\"reportedly\", \"up to\", \"estimated\", \"in the US only\" or "
    "\"according to X\"), adding a reason, cause, benefit, contrast, comparison "
    "or motive, adding a number, date, name or label, or merging facts into a "
    "claim neither supports. A clause that states less than its fact, leaves "
    "out detail, or paraphrases it faithfully has \"exceeds_facts\" false.\n"
    "\"match\" is exactly one of \"exact\" (the fact states the clause word for "
    "word), \"paraphrase\" (the fact states the same thing in different words, "
    "keeping every element the clause asserts), \"partial\" (the clause is "
    "supported only in part, that is some assertion in the clause is "
    "unsupported) or \"none\" (no fact supports the clause). \"the clause omits "
    "part of the fact\" is NOT partial: a clause that merely says less than its "
    "fact is \"exact\" or \"paraphrase\" with \"exceeds_facts\" false. A clause "
    "whose \"match\" is \"none\" is unsupported, and so is a clause whose "
    "\"exceeds_facts\" is true, whatever its \"match\".\n"
    "\"difference\" must describe what the CLAUSE asserts that the facts do not "
    "(the dropped hedge, the changed number, the added reason). Leave it \"\" "
    "when \"exceeds_facts\" is false, and never describe what the clause "
    "omits.\n"
    "Three short examples:\n"
    "F1: \"The joystick sensors are magnetic TMR sensors, a design meant to "
    "reduce drift.\" Clause \"The joystick sensors are magnetic TMR sensors\" "
    "-> match \"paraphrase\", exceeds_facts false, difference \"\".\n"
    "F2: \"Retailers reportedly began preparing internal listings.\" Clause "
    "\"Retailers began preparing internal listings\" -> match \"paraphrase\", "
    "exceeds_facts true, difference \"drops the hedge reportedly\".\n"
    "F3: \"The update ships on November 2.\" Clause \"The update ships on "
    "November 2 to fix the launch issues\" -> match \"partial\", exceeds_facts "
    "true, difference \"adds a reason the facts do not state\".\n"
    "Reply with JSON only, no prose and no code fences, in exactly this shape:\n"
    '{"clauses":[{"clause":"...","fact_ids":["F1"],"match":"exact",'
    '"exceeds_facts":false,"difference":""}],"unsupported_claims":["..."],'
    '"rumors_stated_as_fact":["..."],"unsupported_regional":["..."],'
    '"costs_described_as_received":["..."],"invented_labels":["..."],'
    '"category_claims":["..."]}\n'
    "List every factual clause of the article in \"clauses\". Keep the "
    "\"clause\" text short. For each clause put the number(s) of the sheet "
    "fact(s) it rests on in \"fact_ids\" (always include the key; use [] when "
    "no fact applies; a clause that passes must cite at least one fact id, and "
    "an id that is not in the sheet is a fabrication) and always include "
    "\"exceeds_facts\" and \"difference\".\n"
    "When a cited fact's kind is \"statement\", the clause must name the same "
    "speaker as that fact (its origin, affiliation or listed speaker; a person "
    "listed as the fact's speaker is that fact's speaker), or attribute it with "
    "\"says\" or \"according to\" "
    "and that speaker; a clause that credits the statement to a group (\"the "
    "team\", \"the narrative team\") or to anyone other than the fact's speaker "
    "is unsupported.\n"
    "A clause that attributes to a party a statement about that same party's "
    "silence -- writing that X said, stated or confirmed that X has not "
    "revealed, announced or confirmed something -- is unsupported: set "
    "\"exceeds_facts\" true and describe the invented attribution in "
    "\"difference\". A fact that records a subject's silence is the outlet's "
    "own observation, not a statement by the silent party, so the clause must "
    "never credit the silent party with saying it.\n"
    "Never accept a clause that uses a relative-time word (today, now, "
    "currently, tonight, this week, yesterday, tomorrow, recently, soon) when "
    "the facts give a calendar date; such a clause is unsupported unless the "
    "word is part of a quoted name.\n"
    "In \"unsupported_claims\" list any factual clause (full text) the sheet "
    "does not support. In \"rumors_stated_as_fact\" list anything the sheet "
    "marks as a rumor (kind \"rumor\") that the article states as fact. In "
    "\"unsupported_regional\" list any region-specific price or availability "
    "the article states that the sheet does not contain. In "
    "\"costs_described_as_received\" list clauses that describe a price or cost "
    "from the sheet as something the player receives, earns or is given. In "
    "\"invented_labels\" list labels the article uses that the sheet never "
    "uses, such as \"mid-tier\". In \"category_claims\" list claims that "
    "categorize the game or mode (such as \"an extraction shooter\") when the "
    "sheet does not state that category. Do not add claims, do not edit the "
    "article and do not add fields."
)


#: Why the verifier's separate flag lists mean a clause must go. They travel with the clause so the repair
#: step is told the truth instead of "flagged as unsupported by the facts".
LIST_FLAG_REASONS = {
    "rumors_stated_as_fact": (
        "the facts sheet marks this as a rumor and the checker does not accept a sentence built on a rumor; "
        "delete the sentence unless the rumor is what the article is about"
    ),
    "unsupported_regional": "states a region-specific price or availability that the facts sheet does not contain",
    "costs_described_as_received": "describes a price or cost as something the player receives, earns or is given",
    "invented_labels": "uses a label the facts sheet never uses",
    "category_claims": "categorizes the game or mode in a way the facts sheet does not state",
}


def _list_flag_details(model_result: dict, existing: list[dict]) -> list[dict]:
    """``{"clause", "reason", "category"}`` for every clause the verifier put on one of its separate lists.

    A clause that already has a detail entry without a reason (the model's own per-clause verdict) gets the
    reason added to that entry; a clause with a code check's reason keeps it.
    """
    by_key = {_clause_key(item.get("clause", "")): item for item in existing if isinstance(item, dict)}
    added: list[dict] = []
    for category, reason in LIST_FLAG_REASONS.items():
        for clause in model_result.get(category) or []:
            key = _clause_key(clause)
            entry = by_key.get(key)
            if entry is None:
                entry = {"clause": clause, "reason": reason, "category": category}
                by_key[key] = entry
                added.append(entry)
            elif not str(entry.get("reason") or "").strip():
                entry["reason"] = reason
                entry["category"] = category
    return added


@dataclass
class VerifyReport:
    """Outcome of the verifier stage for one article."""

    id: str
    passed: bool
    writer_family: str | None
    verifier_family: str | None
    verifier_provider: str | None
    verifier_model: str | None
    unsupported: list[str] = field(default_factory=list)
    unsupported_detail: list[dict] = field(default_factory=list)
    unmatched_numbers: list[str] = field(default_factory=list)
    unmatched_detail: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    model_sentences: list[dict] = field(default_factory=list)
    writer_families: list[str] = field(default_factory=list)
    error: str | None = None
    duplicate_sources: str | None = None
    failure_reason: str | None = None
    finish_reason: str | None = None
    token_usage: dict | None = None
    raw_response: Any = None
    repair: dict | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "passed": self.passed,
            "writer_family": self.writer_family,
            "writer_families": self.writer_families,
            "verifier_family": self.verifier_family,
            "verifier_provider": self.verifier_provider,
            "verifier_model": self.verifier_model,
            "unsupported": self.unsupported,
            "unsupported_detail": self.unsupported_detail,
            "unmatched_numbers": self.unmatched_numbers,
            "unmatched_detail": self.unmatched_detail,
            "notes": self.notes,
            "model_sentences": self.model_sentences,
            "error": self.error,
            "duplicate_sources": self.duplicate_sources,
            "failure_reason": self.failure_reason,
            "finish_reason": self.finish_reason,
            "token_usage": self.token_usage,
            "raw_response": self.raw_response,
            "repair": self.repair,
        }


# --- model check -------------------------------------------------------------


def _fold(text: object) -> str:
    """Lowercase, diacritics-folded text for tolerant phrase matching."""
    decomposed = unicodedata.normalize("NFKD", str(text or "").lower())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _mentions(text: object, name: object) -> bool:
    """True when ``name`` appears in ``text`` on word boundaries, folded."""
    haystack = _fold(text)
    needle = _fold(name).strip()
    if not needle:
        return False
    return re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", haystack) is not None


_SENTENCE_MATCH_THRESHOLD = 0.70
_ROLE_LEADER_PATTERN = "|".join(
    sorted((re.escape(word) for word in facts_module._COREFERENCE_LEADERS), key=len, reverse=True)
)
_ROLE_NOUN_PATTERN = "|".join(
    sorted((re.escape(word) for word in facts_module._COREFERENCE_NOUNS), key=len, reverse=True)
)
_ROLE_PHRASE_RE = re.compile(
    rf"\b(?:{_ROLE_LEADER_PATTERN})\s+(?:{_ROLE_NOUN_PATTERN})\b",
    re.IGNORECASE,
)


def _match_sentence(clause: object, sentences: list[str]) -> tuple[str, float]:
    """The article sentence carrying the largest share of the clause's content words."""
    clause_words = gates._content_words(str(clause or ""))
    if not clause_words:
        return "", 0.0
    best_sentence = ""
    best_ratio = 0.0
    for sentence in sentences:
        sentence_words = gates._content_words(sentence)
        ratio = len(clause_words & sentence_words) / len(clause_words)
        if ratio > best_ratio:
            best_sentence = sentence
            best_ratio = ratio
    return best_sentence, best_ratio


#: Speaker types a verified evidence entry may name as a fact's speaker. An
#: outlet citing itself or an anonymous source is never a speaker to credit.
_EVIDENCE_SPEAKER_TYPES = ("person", "organization")


def _evidence_speakers(claim: dict) -> list[tuple[str, str]]:
    """The people and organizations a fact's verified evidence names as speaker.

    A merged fact keeps its ``origin`` (often the company) but records who was
    quoted in each source's evidence entry: "Jeff Fisher" for an Nvidia fact.
    Only entries that passed verification count, and each speaker once.
    """
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in claim.get("evidence") or []:
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        name = str(entry.get("speaker") or "").strip()
        speaker_type = facts_module._normalize_speaker_type(entry.get("speaker_type"))
        if not name or name.lower() == "unstated" or speaker_type not in _EVIDENCE_SPEAKER_TYPES:
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        found.append((name, speaker_type))
    return found


def _sheet_speakers(facts: dict) -> set[str]:
    speakers: set[str] = set()
    for claim in facts.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        for key in ("speaker", "origin", "affiliation"):
            name = str(claim.get(key) or "").strip()
            if name and name.lower() != "unstated":
                speakers.add(name)
        for name, _speaker_type in _evidence_speakers(claim):
            speakers.add(name)
    return speakers


def _speaker_type(claim: dict, speaker: str, field: str) -> str:
    declared = facts_module._normalize_speaker_type(claim.get("speaker_type"))
    if declared in ("person", "organization", "outlet"):
        return declared
    if field in ("affiliation", "outlet"):
        return "organization" if field == "affiliation" else "outlet"
    key = facts_module._origin_key(speaker)
    words = key.split()
    if len(words) < 2:
        return ""
    if words[-1] in facts_module._CORPORATE_SUFFIXES:
        return "organization"
    if facts_module._matches_organization(speaker, facts_module.load_organizations()):
        return "organization"
    return "person"


def _speaker_names(claim: dict, facts: dict) -> set[str]:
    """Every accepted spelling for a statement fact's speaker."""
    aliases = facts_module.load_origin_aliases()
    sheet_speakers = _sheet_speakers(facts)
    entries: list[tuple[str, str]] = []
    for field in ("origin", "affiliation", "speaker"):
        name = str(claim.get(field) or "").strip()
        if name and name.lower() != "unstated":
            entries.append((name, field))
    if not entries:
        entries = [(name, "outlet") for name in _fact_speakers(claim, facts)]
    names: set[str] = set()
    for speaker, field in entries:
        names |= facts_module._evidence_speaker_names(
            speaker,
            aliases,
            speaker_type=_speaker_type(claim, speaker, field),
            sheet_speakers=sheet_speakers,
        )
    # The person a source quoted for this fact is also its speaker, even when
    # the fact's origin is the company they speak for.
    for speaker, speaker_type in _evidence_speakers(claim):
        names |= facts_module._evidence_speaker_names(
            speaker,
            aliases,
            speaker_type=speaker_type,
            sheet_speakers=sheet_speakers,
        )
    return names


_SAY_VERBS = (
    r"(?:said|says|added|adds|told|tells|explained|explains|noted|notes|stated|states|"
    r"confirmed|confirms|announced|announces|revealed|wrote|writes)"
)
_CONTINUED_SPEAKER_RE = re.compile(
    rf"^\W*(?P<who>he|she|the (?:{_ROLE_NOUN_PATTERN}))\s+(?:(?:has|also|then|later)\s+){{0,2}}{_SAY_VERBS}\b",
    re.I,
)
#: How many "He said ... He also said ..." sentences may stand between a sentence and its speaker.
_CONTINUED_SPEAKER_MAX_LINKS = 3


def _sheet_people(facts: dict) -> set[str]:
    """Folded full names and surnames of the people the sheet records as speakers."""
    people: set[str] = set()
    for claim in facts.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        found = [name for name, kind in _evidence_speakers(claim) if kind == "person"]
        if facts_module._normalize_speaker_type(claim.get("speaker_type")) == "person":
            found.append(str(claim.get("speaker") or ""))
        for name in found:
            folded = _fold(name).strip()
            if folded:
                people |= {folded, folded.split()[-1]}
    return people


def _continues_named_speaker(
    sentence: str, names: set[str], body: str, sentence_start: int, facts: dict
) -> bool:
    """True when "He said ..." or "The studio added ..." follows on from a named speaker.

    'Cold Symmetry said: "To see a million players ..." The studio added: "We're immensely
    grateful ..."' (2026-12-26): the second quote was rejected because a publisher was named
    two paragraphs up. The sentence just before, in the same paragraph, must credit one of
    ``names`` with a speaking verb, or itself continue such a sentence. "He" and "she" only
    stand for a person, "the studio" never does, and a second possible speaker of that kind
    in either sentence leaves it unresolved.
    """
    opening = _CONTINUED_SPEAKER_RE.match(_QUOTED_SPAN_RE.sub(" ", sentence))
    if not opening:
        return False
    who = opening.group("who").lower()
    personal = who in ("he", "she")
    people = _sheet_people(facts)
    wanted = {name for name in names if (_fold(name).strip() in people) == personal}
    speakers = people if personal else {
        speaker for speaker in _sheet_speakers(facts) if _fold(speaker).strip() not in people
    }
    rivals = {
        speaker for speaker in speakers
        if not any(_mentions(speaker, name) or _mentions(name, speaker) for name in wanted)
    }
    if not wanted or any(_mentions(_QUOTED_SPAN_RE.sub(" ", sentence), rival) for rival in rivals):
        return False
    paragraph = re.split(r"\n\s*\n", body[:sentence_start])[-1]
    before = [part for part in _article_sentences(paragraph) if part.strip()]
    for previous in list(reversed(before))[:_CONTINUED_SPEAKER_MAX_LINKS]:
        plain = _QUOTED_SPAN_RE.sub(" ", previous)
        if any(_mentions(plain, rival) for rival in rivals):
            return False
        if any(
            re.search(
                rf"(?<!\w){re.escape(_fold(name).strip())}(?:,[^,]{{1,60}},)?\s+(?:(?:has|have|also)\s+){{0,2}}{_SAY_VERBS}\b",
                _fold(plain),
            )
            for name in wanted
        ):
            return True
        link = _CONTINUED_SPEAKER_RE.match(plain)
        if not link or link.group("who").lower() != who:
            return False
    return False


def _sentence_names_speaker(
    sentence: str,
    names: set[str],
    body: str,
    sentence_start: int,
    facts: dict | None = None,
) -> bool:
    if not sentence or not names:
        return False
    if any(_mentions(sentence, name) for name in names):
        return True
    if facts and _continues_named_speaker(sentence, names, body, sentence_start, facts):
        return True
    aliases = facts_module.load_origin_aliases()
    for match in _ROLE_PHRASE_RE.finditer(sentence):
        resolved = facts_module._nearest_preceding_organization(
            body,
            sentence_start + match.start(),
            aliases,
        )
        if resolved and any(
            _mentions(resolved, name) or _mentions(name, resolved) for name in names
        ):
            return True
    return False


def _article_sentences(body: str) -> list[str]:
    """The article body's sentences, never running across a Markdown block boundary.

    The body is cut at blank lines, headings and list items first, then each
    block is split into sentences, so every clause is judged by its own sentence.
    """
    return [sentence for block in _BLOCK_BREAK_RE.split(body) for sentence in gather._split_sentences(block)]


def _relative_time_hits(text: object, words: tuple[str, ...]) -> list[str]:
    """Relative-time words in ``text`` outside any quoted span or "as soon as" (model-independent)."""
    folded = _fold(gates.strip_protected_names(text))
    spans = [(match.start(), match.end()) for match in _QUOTED_SPAN_RE.finditer(folded)]
    spans += [(match.start(), match.end()) for match in _CONJUNCTION_SPAN_RE.finditer(folded)]
    hits: list[str] = []
    for word in words:
        needle = _fold(word).strip()
        if not needle:
            continue
        for match in re.finditer(rf"(?<!\w){re.escape(needle)}(?!\w)", folded):
            if any(start <= match.start() and match.end() <= end for start, end in spans):
                continue
            hits.append(match.group(0))
    return hits


def _facts_by_id(facts: Any) -> dict[str, dict]:
    """The sheet's claims keyed by their number (F1, F2, ...)."""
    claims = facts.get("claims") if isinstance(facts, dict) else None
    if not isinstance(claims, list):
        return {}
    return {
        f"F{index}": claim
        for index, claim in enumerate(claims, start=1)
        if isinstance(claim, dict)
    }


def _link_key(url: object) -> str:
    """Match key for a source URL: scheme/``www.``, fragment and trailing slash dropped."""
    text = str(url or "").strip().lower()
    text = re.sub(r"^https?://", "", text)
    text = re.sub(r"^www\.", "", text)
    return text.split("#", 1)[0].rstrip("/")


def _fact_speakers(claim: dict, facts: dict) -> list[str]:
    """Names a ``statement`` fact may be attributed to: its origin/affiliation, or
    the outlet that published it when the speaker is unstated."""
    names: list[str] = []
    for key in ("origin", "affiliation", "speaker"):
        value = str(claim.get(key) or "").strip()
        if value and value.lower() != "unstated":
            names.append(value)
    if names:
        return names
    url_key = _link_key(claim.get("source_url"))
    for source in facts.get("sources") or []:
        if not isinstance(source, dict):
            continue
        if url_key and _link_key(source.get("link")) == url_key:
            name = str(source.get("source_name") or "").strip()
            if name:
                names.append(name)
    return names


def _accusation_contradicted(
    accusation: object,
    clauses: list[dict],
    unsupported_clauses: list[str],
    sentences: list[str],
    by_id: dict[str, dict],
) -> bool:
    """True when the checker's own clause verdicts show an ``unsupported_claims`` item is supported.

    The free-text ``unsupported_claims`` list carries no fact id and no article sentence, so
    one stray entry fails the whole draft. An entry is dropped only when all of these hold:
    a clause the checker itself judged fully supported (and code did not flag) matches an
    article sentence that shares at least half of the entry's content words, and a fact that
    clause cites states every one of the entry's content words. Anything else, such as an
    invented figure, a reversed meaning or a claim no cited fact contains, stays a failure.
    """
    words = gates._content_words(str(accusation or ""))
    if not words:
        return False
    flagged = {_clause_key(clause) for clause in unsupported_clauses}
    for item in clauses:
        if _clause_key(item["clause"]) in flagged or not _clause_supported(item):
            continue
        sentence, ratio = _match_sentence(item["clause"], sentences)
        if ratio < _SENTENCE_MATCH_THRESHOLD:
            continue
        if len(words & gates._content_words(sentence)) * 2 < len(words):
            continue
        for fact_id in item.get("fact_ids") or []:
            fact = by_id.get(str(fact_id))
            text = str((fact or {}).get("value") or (fact or {}).get("claim") or "")
            if text and words <= gates._content_words(text):
                return True
    return False


def _clause_supported(item: dict) -> bool:
    """True when a model clause asserts nothing beyond the cited facts.

    With the current verdict format the decision is ``match`` not ``none`` and
    ``exceeds_facts`` false, so a ``partial`` match that only states less than
    its fact passes. A verdict written before ``exceeds_facts`` existed (a
    stored report) falls back to the previous rule: ``exact`` or ``paraphrase``
    with an empty ``difference``.
    """
    if "exceeds_facts" not in item:
        if item.get("match") not in ("exact", "paraphrase"):
            return False
        return not str(item.get("difference") or "").strip()
    if str(item.get("match")) == "none":
        return False
    return not item.get("exceeds_facts")


def _statement_attribution_ok(
    item: dict,
    facts: dict,
    by_id: dict[str, dict],
    *,
    sentence: str = "",
    body: str = "",
    sentence_start: int = 0,
) -> tuple[bool, bool]:
    """Check a ``statement`` fact's speaker in the clause, then its sentence.

    Returns ``(ok, used_sentence)``. ``used_sentence`` is true when the clause
    itself does not name the speaker but the article sentence carrying it does.
    """
    used_sentence = False
    clause = item.get("clause")
    satisfied: list[set[str]] = []
    unmet: list[set[str]] = []
    for fact_id in item.get("fact_ids") or []:
        claim = by_id.get(str(fact_id))
        if not isinstance(claim, dict):
            continue
        if str(claim.get("kind") or "").strip().lower() != "statement":
            continue
        names = _speaker_names(claim, facts)
        if not names:
            continue
        if any(_mentions(clause, name) for name in names):
            satisfied.append(names)
            continue
        if _sentence_names_speaker(sentence, names, body, sentence_start, facts):
            used_sentence = True
            satisfied.append(names)
            continue
        unmet.append(names)
    # Two outlets often carry the same quote, and only one of them may put the
    # attribution cue in the quote's own sentence: that copy keeps the person
    # ("Marty Stratton"), the other only their organization ("id Software").
    # The organization-only copy is covered when a co-cited fact whose speakers
    # include every one of its names is attributed in the sentence.
    for names in unmet:
        if not any(names <= other for other in satisfied):
            return False, False
    return True, used_sentence


RELATIVE_TIME_REASON = (
    "the facts support it, but it uses {words}, which goes out of date: keep the sentence without "
    "that word, or give the calendar date the facts state"
)
SPEAKER_REASON = (
    "the facts support it, but as a statement by {speakers}: name that speaker in this same sentence"
)


def _speaker_reason(item: dict, by_id: dict[str, dict]) -> str:
    """The repair reason for a statement whose sentence does not name who said it."""
    speakers: list[str] = []
    for fact_id in item.get("fact_ids") or []:
        claim = by_id.get(str(fact_id)) or {}
        if str(claim.get("kind") or "").strip().lower() != "statement":
            continue
        named = [name for name, _kind in _evidence_speakers(claim)] or [
            str(claim.get(key) or "").strip() for key in ("speaker", "origin")
        ]
        speakers += [name for name in named if name and name.lower() != "unstated"][:1]
    return SPEAKER_REASON.format(speakers=" and ".join(_dedupe(speakers)) or "the speaker the fact lists")


def _numbered_facts(facts: dict) -> str:
    claims = facts.get("claims")
    if not isinstance(claims, list) or not claims:
        return json.dumps(facts, indent=2, ensure_ascii=False)
    lines: list[str] = []
    for index, claim in enumerate(claims, start=1):
        text = str(claim.get("claim", "")).strip()
        value = str(claim.get("value", "")).strip()
        line = f"F{index}: {text!r}" + (f" (value: {value!r})" if value else "")
        attribution: list[str] = []
        kind = str(claim.get("kind") or "").strip()
        if kind:
            attribution.append(f"kind {kind}")
        listed: set[str] = set()
        for field_name in ("origin", "affiliation"):
            name = str(claim.get(field_name) or "").strip()
            if name and name.lower() != "unstated":
                attribution.append(f"{field_name} {name}")
                listed.add(name.lower())
        if kind.lower() == "statement":
            speakers = [
                name for name, _speaker_type in _evidence_speakers(claim)
                if name.lower() not in listed
            ]
            if speakers:
                attribution.append("speaker " + " / ".join(speakers))
        if attribution:
            line += f" [{'; '.join(attribution)}]"
        lines.append(line)
    return "\n".join(lines)


def _known_fact_ids(facts: Any) -> set[str] | None:
    """Return the valid fact ids (F1, F2, ...) for a sheet, or None when unknown."""
    claims = facts.get("claims") if isinstance(facts, dict) else None
    if not isinstance(claims, list) or not claims:
        return None
    return {f"F{index}" for index in range(1, len(claims) + 1)}


def build_prompt(article: str, facts: Any) -> str:
    if isinstance(facts, dict):
        sheet = _numbered_facts(facts)
    elif isinstance(facts, str):
        sheet = facts
    else:
        sheet = json.dumps(facts, indent=2, ensure_ascii=False)
    return f"{SYSTEM_INSTRUCTION}\n\nArticle:\n{_as_text(article)}\n\nFacts sheet:\n{sheet}\n\nJSON:"


def _extract_json(text: str) -> Any:
    text = text.strip()
    match = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if match:
        text = match.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _with_clause_defaults(data: Any, *, stored: bool = False) -> Any:
    """Return ``data`` with missing per-clause keys filled.

    ``fact_ids`` and ``difference`` are always filled: the prompt asks for
    ``[]``/``""`` on clauses where they do not apply, and those omissions do not
    change whether a clause is supported.

    ``exceeds_facts`` is filled **only when loading a stored report**
    (``stored=True``). A live verifier reply must carry it: a clause that omits
    ``exceeds_facts`` (or gives it a non-boolean) has not answered the question
    that decides whether the clause passes, so it is left untouched for
    :func:`schema_errors` to reject as ``verifier_output_invalid``. The same
    clause read back from a stored report falls back to the previous rule in
    :func:`_clause_supported`. ``match`` is deliberately *not* defaulted: a
    missing ``match`` is always a malformed verdict. Non-dict payloads are
    returned untouched.
    """
    if not isinstance(data, dict):
        return data
    clauses = data.get("clauses")
    if not isinstance(clauses, list):
        return data
    normalized: list[Any] = []
    for clause in clauses:
        if not isinstance(clause, dict):
            normalized.append(clause)
            continue
        filled = {
            **clause,
            "fact_ids": clause.get("fact_ids", []),
            "difference": clause.get("difference", ""),
        }
        if stored:
            filled["exceeds_facts"] = clause.get("exceeds_facts", False)
        normalized.append(filled)
    return {**data, "clauses": normalized}


def _model_check(
    article: Any,
    facts: Any,
    *,
    run_state: RunState | None,
    generate: Callable[..., Generation],
    prompt: str | None,
    relative_time_words: tuple[str, ...] = DEFAULT_RELATIVE_TIME_WORDS,
    **kwargs: Any,
) -> tuple[Generation, dict]:
    prompt = prompt if prompt is not None else build_prompt(article, facts)
    generation = generate("verifier", prompt, run_state=run_state, **kwargs)

    empty = {
        "ok": False,
        "error": None,
        "clauses": [],
        "unsupported_clauses": [],
        "unsupported_detail": [],
        "unsupported_claims": [],
        "rumors_stated_as_fact": [],
        "unsupported_regional": [],
        "costs_described_as_received": [],
        "invented_labels": [],
        "category_claims": [],
        "notes": [],
    }

    # finish_reason="length" means the output is truncated JSON. It must never be
    # parsed. The provider layer now falls back to the next verifier instead of
    # returning a truncated reply; this stays as a fail-closed guard.
    if generation.finish_reason == "length":
        return generation, {
            **empty,
            "error": "verifier output truncated (finish_reason=length); output was not parsed",
        }

    raw = generation.value
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str):
        if not raw.strip():
            return generation, {**empty, "error": "verifier returned no output"}
        try:
            data = _extract_json(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            return generation, {**empty, "error": f"verifier output is not valid JSON: {exc}"}
    else:
        return generation, {**empty, "error": "verifier returned no output"}

    # Live output: do *not* default ``exceeds_facts``. A clause that omits it
    # cannot be checked for claiming more than its facts, so schema validation
    # below rejects the reply as ``verifier_output_invalid``.
    data = _with_clause_defaults(data)
    errors = schema_errors(data, VERIFIER_SCHEMA)
    if errors:
        return generation, {**empty, "error": "verifier JSON failed schema validation: " + "; ".join(errors)}

    # A clause that passes (its match is not "none" and it does not exceed the
    # facts) must cite at least one sheet fact id. A cited id we did not number
    # is a hallucinated reference, so it is an invalid output, not a rejection.
    clauses = data["clauses"]
    missing_fact = [
        item["clause"]
        for item in clauses
        if _clause_supported(item) and not item.get("fact_ids")
    ]
    if missing_fact:
        return generation, {
            **empty,
            "error": "supported clause without a cited fact_id: "
            + "; ".join(missing_fact),
        }
    known_ids = _known_fact_ids(facts)
    if known_ids is not None:
        unknown_ids = {
            str(fact_id)
            for item in clauses
            if _clause_supported(item)
            for fact_id in item.get("fact_ids") or []
            if str(fact_id) not in known_ids
        }
        if unknown_ids:
            return generation, {
                **empty,
                "error": "clause cites a fact_id not in the sheet: " + "; ".join(sorted(unknown_ids)),
            }

    # Code rules on top of the model's verdict, independent of its reasoning: a
    # clause is unsupported when its match is "none", when it asserts more than
    # its facts ("exceeds_facts" true) or when a stored verdict predates the
    # field and its match/difference fail the previous rule; a clause resting on
    # a statement fact must name that fact's speaker; and a relative-time word
    # outside a quoted name is unsupported. A partial match that merely states
    # less than its fact does not fail: it stays visible as a note.
    by_id = _facts_by_id(facts)
    body = _split_front_matter(_as_text(article))[1]
    sentences = _article_sentences(body)
    unsupported_clauses: list[str] = []
    unsupported_detail: list[dict] = []
    notes: list[str] = []
    for item in clauses:
        clause = item["clause"]
        best_sentence, ratio = _match_sentence(clause, sentences)
        sentence = best_sentence if ratio >= _SENTENCE_MATCH_THRESHOLD else ""
        sentence_start = body.find(sentence) if sentence else 0
        attribution_ok, used_sentence = _statement_attribution_ok(
            item,
            facts,
            by_id,
            sentence=sentence,
            body=body,
            sentence_start=sentence_start,
        )
        supported = _clause_supported(item)
        time_words = _relative_time_hits(sentence or clause, relative_time_words)
        if not supported or not attribution_ok or time_words:
            unsupported_clauses.append(clause)
            detail = {"clause": clause, "sentence": best_sentence[:300]}
            # A code rule says what it objects to, so the repair fixes that and not the fact.
            reasons = []
            if supported and not attribution_ok:
                reasons.append(_speaker_reason(item, by_id))
            if supported and time_words:
                reasons.append(RELATIVE_TIME_REASON.format(words=", ".join(map(repr, time_words))))
            if reasons:
                detail["reason"] = "; ".join(reasons)
            unsupported_detail.append(detail)
        else:
            if used_sentence:
                notes.append(f"speaker named in sentence: {clause}")
            if item.get("match") == "partial" and item.get("exceeds_facts") is False:
                notes.append(f"partial match kept (states less than its fact): {clause}")
    unsupported_claims: list[str] = []
    for accusation in data["unsupported_claims"]:
        if _accusation_contradicted(accusation, clauses, unsupported_clauses, sentences, by_id):
            notes.append(f"unsupported claim cleared, the checker's own supported clause covers it: {accusation}")
        else:
            unsupported_claims.append(accusation)
    ok = not (
        unsupported_clauses
        or unsupported_claims
        or data["rumors_stated_as_fact"]
        or data["unsupported_regional"]
        or data["costs_described_as_received"]
        or data["invented_labels"]
        or data["category_claims"]
    )
    return generation, {
        "ok": ok,
        "error": None,
        "clauses": clauses,
        "unsupported_clauses": unsupported_clauses,
        "unsupported_detail": unsupported_detail,
        "unsupported_claims": unsupported_claims,
        "rumors_stated_as_fact": data["rumors_stated_as_fact"],
        "unsupported_regional": data["unsupported_regional"],
        "costs_described_as_received": data["costs_described_as_received"],
        "invented_labels": data["invented_labels"],
        "category_claims": data["category_claims"],
        "notes": notes,
    }


# --- configuration -----------------------------------------------------------


def load_verify_config(path: str | Path | None = None) -> dict:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raw = {}
    section = raw.get("verify") or {}
    whitelist = []
    for entry in section.get("number_whitelist") or []:
        if isinstance(entry, str):
            whitelist.append({"pattern": entry, "context": None})
        elif isinstance(entry, dict) and entry.get("pattern"):
            whitelist.append({"pattern": entry["pattern"], "context": entry.get("context")})
    words = section.get("relative_time_words")
    if isinstance(words, (list, tuple)):
        relative_time_words = tuple(str(word) for word in words if str(word).strip())
    else:
        relative_time_words = DEFAULT_RELATIVE_TIME_WORDS
    terms = section.get("company_claim_terms")
    if isinstance(terms, (list, tuple)):
        company_claim_terms = tuple(str(term) for term in terms if str(term).strip())
    else:
        company_claim_terms = DEFAULT_COMPANY_CLAIM_TERMS
    return {
        "list_markers": section.get("list_markers") or DEFAULT_LIST_MARKERS,
        "whitelist": whitelist,
        "relative_time_words": relative_time_words,
        "company_claim_terms": company_claim_terms,
    }


# --- code check --------------------------------------------------------------

_MONTHS = (
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
)

_MODEL_RE = re.compile(
    r"(?<![\w.])(?:rtx|gtx|rx|arc|ryzen|threadripper|snapdragon|dimensity|exynos|tensor)"
    r"\s?\d{2,5}(?:\s?(?:xtx|xt|ti|super|x3d|g))?(?![\w])",
    re.I,
)
_RESOLUTION_RE = re.compile(r"(?<![\w.])(\d{3,4})\s*[x×]\s*(\d{3,4})(?![\w])")
_BROAD_RESOLUTION_RE = re.compile(
    r"(?<![\w.])(4k|8k|1080p|1440p|2160p|900p|720p|480p)(?![\w])", re.I
)
_SPEC_RE = re.compile(
    r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s?"
    r"(gib|mib|gb|tb|mb|kb|ghz|mhz|hz|kw|w|fps|nm|mm|mah|wh|bits|bit|cores|core|cuda|vram|tflops|tops|ppi|dpi|ms)"
    r"(?![\w])",
    re.I,
)
_PRICE_RE = re.compile(
    r"(?<![\w])(?:US\$|USD|GBP|INR|Rs\.?|₹|£|\$)\s?(\d[\d,]*(?:\.\d+)?)"
    r"\s?(million|billion|mn|bn|k|m)?(?![\w])",
    re.I,
)
_PRICE_SUFFIX_RE = re.compile(
    r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s?(k)?\s?(USD|GBP|INR|Rs)(?![\w])", re.I
)
_PERCENT_RE = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)\s?%")
_K_NUMBER_RE = re.compile(r"(?<![\w.])(\d[\d,]*\.\d+)\s?k(?![\w])", re.I)
# "30m", "4.5bn", "30 million", "one million": the magnitude is part of the value,
# so "30m" in a source and "30 million" in an article are the same token. Short
# suffixes must touch the digits ("30 m" may be metres); spelled-out numbers
# count only before "million"/"billion" ("one of the best" is not a value).
_SCALE_WORDS = {
    "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
    "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10",
}
_SCALE_NUMBER_RE = re.compile(
    r"(?<![\w.])(?:(\d[\d,]*(?:\.\d+)?)(?:(mn|bn|m)|\s?(million|billion))"
    r"|(" + "|".join(_SCALE_WORDS) + r")\s(million|billion))(?![\w])",
    re.I,
)
_SCALE_FACTORS = {"m": 10**6, "mn": 10**6, "million": 10**6, "bn": 10**9, "billion": 10**9, "k": 10**3}
_WEEKDAYS = (
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun"
)
_WEEKDAY_PREFIX = rf"(?:\b(?:{_WEEKDAYS})\b[,]?\s+)?"
_DATE_DAY = r"\d{1,2}"
_DATE_ORDINAL = r"(?:st|nd|rd|th)?"
_DATE_WITHIN_YEAR = r"(?:[, ]\s*(\d{4}))?"

#: The words joining the two days of a range: "17 to 28", "17 through 28". A bare "and" counts only after
#: "between" ("between November 17 and 28"), so "November 17 and 28 teams" stays a date and a number.
#: 2026-12-18: "between November 17 and 28" read "28" as a bare number and rejected a correct article.
_RANGE_TO = r"(?:to|through|thru|until|till)"
_RANGE_BETWEEN = r"(?:between\s+)"
_DATE_RANGE_DMY_RE = re.compile(
    rf"(?<![\w.]){_WEEKDAY_PREFIX}({_DATE_DAY}){_DATE_ORDINAL}\s+{_RANGE_TO}\s+({_DATE_DAY})"
    rf"{_DATE_ORDINAL}\s+({_MONTHS})(?![\w])",
    re.I,
)
_DATE_RANGE_MDY_RE = re.compile(
    rf"(?<![\w.]){_WEEKDAY_PREFIX}({_MONTHS})\s+({_DATE_DAY}){_DATE_ORDINAL}"
    rf"\s*[-–]\s*({_DATE_DAY}){_DATE_ORDINAL}(?![\w])",
    re.I,
)
_DATE_RANGE_MDY_TO_RE = re.compile(
    rf"(?<![\w.]){_WEEKDAY_PREFIX}({_MONTHS})\s+({_DATE_DAY}){_DATE_ORDINAL}"
    rf"\s+{_RANGE_TO}\s+({_DATE_DAY}){_DATE_ORDINAL}(?![\w])",
    re.I,
)
_DATE_RANGE_MDY_BETWEEN_RE = re.compile(
    rf"(?<![\w.]){_RANGE_BETWEEN}{_WEEKDAY_PREFIX}({_MONTHS})\s+({_DATE_DAY}){_DATE_ORDINAL}"
    rf"\s+and\s+({_DATE_DAY}){_DATE_ORDINAL}(?![\w])",
    re.I,
)
_DATE_RANGE_DMY_BETWEEN_RE = re.compile(
    rf"(?<![\w.]){_RANGE_BETWEEN}{_WEEKDAY_PREFIX}({_DATE_DAY}){_DATE_ORDINAL}\s+and\s+({_DATE_DAY})"
    rf"{_DATE_ORDINAL}\s+({_MONTHS})(?![\w])",
    re.I,
)
_DATE_MDY_RE = re.compile(
    rf"(?<![\w.]){_WEEKDAY_PREFIX}({_MONTHS})\s+({_DATE_DAY}){_DATE_ORDINAL}"
    rf"{_DATE_WITHIN_YEAR}(?![\w])",
    re.I,
)
_DATE_DMY_RE = re.compile(
    rf"(?<![\w.]){_WEEKDAY_PREFIX}({_DATE_DAY}){_DATE_ORDINAL}\s+({_MONTHS})"
    rf"{_DATE_WITHIN_YEAR}(?![\w])",
    re.I,
)
_DATE_ISO_RE = re.compile(r"(?<![\w.])(\d{4})-(\d{2})-(\d{2})(?![\w])")
_DATE_SLASH_RE = re.compile(r"(?<![\w.])(\d{1,2})/(\d{1,2})/(\d{4})(?![\w])")
_TIME_RE = re.compile(
    r"(?<![\w.])(\d{1,2}):(\d{2})(?::\d{2})?\s?(am|pm|utc|gmt|pt|pst|pdt|et|est|edt|bst|ist)?(?![\w])",
    re.I,
)
#: "PlayStation 5" is a name, not the number 5. The facts may write it "PS5".
_PLAYSTATION_RE = re.compile(r"\bPlayStation\s?([1-5])(?![\w]|[.,]\d)", re.I)
_PS_SHORT_RE = re.compile(r"\bPS([1-5])\b", re.I)
_VERSION_RE = re.compile(r"(?<![\w.])v?(\d+\.\d+\.\d+(?:\.\d+)?)(?![\w.])")
_NUMBER_RE = re.compile(r"(?<![\w.])\d[\d,]*(?:\.\d+)?(?![\w])")


def _decimal_token(number: str, *, thousands: bool = False, scale: int = 1) -> str:
    try:
        value = Decimal(number.replace(",", ""))
    except InvalidOperation:
        return number.lower()
    if thousands:
        value *= 1000
    value *= scale
    return format(value.normalize(), "f")


def _unit_token(unit: str) -> str:
    unit = unit.lower()
    if unit in ("bit", "bits"):
        return "bit"
    if unit in ("core", "cores"):
        return "core"
    return unit


_DATE_PREFIX = "D:"


def _date_token(year: str | None, month: str, day: str) -> str:
    try:
        month_num = int(month)
    except (TypeError, ValueError):
        month_num = int(_month_number(month))
    day_num = int(day)
    if year:
        return f"{_DATE_PREFIX}{year}-{month_num:02d}-{day_num:02d}"
    return f"{_DATE_PREFIX}{month_num:02d}-{day_num:02d}"


def _money(match: re.Match) -> str:
    suffix = (match.group(2) or "").lower()
    return _decimal_token(match.group(1), scale=_SCALE_FACTORS.get(suffix, 1))


def _money_suffix(match: re.Match) -> str:
    return _decimal_token(match.group(1), thousands=bool(match.group(2)))


def _scale_number(match: re.Match) -> str:
    if match.group(4):
        number, suffix = _SCALE_WORDS[match.group(4).lower()], match.group(5)
    else:
        number, suffix = match.group(1), match.group(2) or match.group(3)
    return _decimal_token(number, scale=_SCALE_FACTORS[suffix.lower()])


def _k_number(match: re.Match) -> str:
    return _decimal_token(match.group(1), thousands=True)


def _percent(match: re.Match) -> str:
    return _decimal_token(match.group(1)) + "%"


def _model(match: re.Match) -> str:
    return re.sub(r"\s+", "", match.group(0)).lower()


def _resolution(match: re.Match) -> str:
    return f"{match.group(1)}x{match.group(2)}"


def _broad_resolution(match: re.Match) -> str:
    return match.group(1).lower()


def _spec(match: re.Match) -> str:
    return _decimal_token(match.group(1)) + _unit_token(match.group(2))


def _date_mdy(match: re.Match) -> str:
    return _date_token(match.group(3), match.group(1), match.group(2))


def _date_dmy(match: re.Match) -> str:
    return _date_token(match.group(3), match.group(2), match.group(1))


def _date_iso(match: re.Match) -> str:
    return _date_token(match.group(1), match.group(2), match.group(3))


def _date_slash(match: re.Match) -> str:
    return _date_token(match.group(3), match.group(1), match.group(2))


def _date_range_dmy(match: re.Match) -> list[tuple[str, str]]:
    raw = match.group(0).strip()
    month = match.group(3)
    return [
        (raw, _date_token(None, month, match.group(1))),
        (raw, _date_token(None, month, match.group(2))),
    ]


def _date_range_mdy(match: re.Match) -> list[tuple[str, str]]:
    raw = match.group(0).strip()
    return [
        (raw, _date_token(None, match.group(1), match.group(2))),
        (raw, _date_token(None, match.group(1), match.group(3))),
    ]


def _time(match: re.Match) -> str:
    return f"{match.group(1)}:{match.group(2)}{match.group(3) or ''}".lower()


def _playstation(match: re.Match) -> str:
    return f"ps{match.group(1)}"


def _version(match: re.Match) -> str:
    return match.group(1)


def _number(match: re.Match) -> str:
    return _decimal_token(match.group(0))


_MONTH_NUMBERS = {
    "jan": "1", "feb": "2", "mar": "3", "apr": "4", "may": "5", "jun": "6",
    "jul": "7", "aug": "8", "sep": "9", "oct": "10", "nov": "11", "dec": "12",
}


def _month_number(name: str) -> str:
    return _MONTH_NUMBERS[name[:3].lower()]


_STEPS: list[tuple[re.Pattern, Callable[[re.Match], str | list[tuple[str, str]]]]] = [
    (_PLAYSTATION_RE, _playstation),
    (_PRICE_RE, _money),
    (_PRICE_SUFFIX_RE, _money_suffix),
    (_SCALE_NUMBER_RE, _scale_number),
    (_K_NUMBER_RE, _k_number),
    (_PERCENT_RE, _percent),
    (_MODEL_RE, _model),
    (_RESOLUTION_RE, _resolution),
    (_BROAD_RESOLUTION_RE, _broad_resolution),
    (_SPEC_RE, _spec),
    (_DATE_RANGE_DMY_BETWEEN_RE, _date_range_dmy),
    (_DATE_RANGE_MDY_BETWEEN_RE, _date_range_mdy),
    (_DATE_RANGE_DMY_RE, _date_range_dmy),
    (_DATE_RANGE_MDY_RE, _date_range_mdy),
    (_DATE_RANGE_MDY_TO_RE, _date_range_mdy),
    (_DATE_MDY_RE, _date_mdy),
    (_DATE_DMY_RE, _date_dmy),
    (_DATE_ISO_RE, _date_iso),
    (_DATE_SLASH_RE, _date_slash),
    (_TIME_RE, _time),
    (_VERSION_RE, _version),
    (_NUMBER_RE, _number),
]


def _split_front_matter(text: str) -> tuple[str, str]:
    match = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", text, re.DOTALL)
    return (match.group(1), match.group(2)) if match else ("", text)


_SOURCES_HEADING_RE = re.compile(r"^#{1,6}[ \t]+sources[ \t]*$", re.IGNORECASE | re.MULTILINE)


def find_sources_heading(article: Any) -> str | None:
    """Return a body Sources heading when the article repeats front-matter sources.

    The news page renders Sources from the front matter ``sources`` field, so a
    Sources section in the Markdown body would duplicate it. The front matter is
    stripped before searching, so its ``sources:`` key is never matched.
    """
    _front, body = _split_front_matter(_as_text(article))
    match = _SOURCES_HEADING_RE.search(body)
    return match.group(0).strip() if match else None


def _extract_from_line(line: str, context: str) -> list[dict]:
    found: list[dict] = []

    def record(
        normalizer: Callable[[re.Match], str | list[tuple[str, str]]],
    ) -> Callable[[re.Match], str]:
        def repl(match: re.Match) -> str:
            result = normalizer(match)
            if isinstance(result, str):
                found.append({"raw": match.group(0).strip(), "token": result, "line": context})
            else:
                found.extend(
                    {"raw": raw, "token": token, "line": context} for raw, token in result
                )
            return " " * len(match.group(0))

        return repl

    remaining = line
    for pattern, normalizer in _STEPS:
        remaining = pattern.sub(record(normalizer), remaining)
    return found


def extract_values(text: str, config: dict) -> list[dict]:
    """Extract every checkable value from ``text`` (one entry per occurrence)."""
    markers = re.compile(config["list_markers"])
    values: list[dict] = []
    for raw_line in text.splitlines():
        line = markers.sub("", raw_line, count=1)
        line = re.sub(r"https?://\S+", " ", line)
        values.extend(_extract_from_line(line, raw_line))
    return values


def _whitelisted(value: dict, config: dict) -> bool:
    for entry in config["whitelist"]:
        if re.fullmatch(entry["pattern"], value["token"]):
            if not entry["context"] or re.search(entry["context"], value["line"]):
                return True
    return False


def _facts_text(facts: dict) -> str:
    parts: list[str] = []
    for claim in facts.get("claims") or []:
        parts.append(str(claim.get("claim", "")))
        parts.append(str(claim.get("value", "")))
    return "\n".join(parts)


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _date_parts(token: str) -> dict | None:
    if not token.startswith(_DATE_PREFIX):
        return None
    parts = token[len(_DATE_PREFIX):].split("-")
    if len(parts) == 3:
        return {"year": parts[0], "month": parts[1], "day": parts[2]}
    return {"year": None, "month": parts[0], "day": parts[1]}


def _date_in_facts(token: str, facts_tokens: set[str]) -> bool:
    want = _date_parts(token)
    if want is None:
        return False
    for candidate in facts_tokens:
        have = _date_parts(candidate)
        if have is None or have["month"] != want["month"] or have["day"] != want["day"]:
            continue
        if want["year"] is not None and have["year"] is not None:
            return want["year"] == have["year"]
        return True
    return False


def code_check(article: Any, facts: dict, config: dict) -> dict:
    """Check the article body's values against the facts sheet (model-independent)."""
    _front, body = _split_front_matter(_as_text(article))
    article_values = extract_values(body, config)
    facts_text = _facts_text(facts)
    facts_tokens = {value["token"] for value in extract_values(facts_text, config)}
    facts_tokens |= {_playstation(match) for match in _PS_SHORT_RE.finditer(facts_text)}

    unmatched: list[str] = []
    detail: list[dict] = []
    for value in article_values:
        if value["token"] in facts_tokens or _whitelisted(value, config):
            continue
        if value["token"].startswith(_DATE_PREFIX) and _date_in_facts(value["token"], facts_tokens):
            continue
        if value["raw"] not in unmatched:
            detail.append({"raw": value["raw"], "sentence": _sentence_with(value["line"], value["raw"])})
        unmatched.append(value["raw"])
    return {
        "ok": not unmatched,
        "unmatched": _dedupe(unmatched),
        "unmatched_detail": detail,
        "checked": len(article_values),
    }


def _sentence_with(line: str, raw: str) -> str:
    """The sentence of ``line`` that contains ``raw`` (the whole line if none does)."""
    for sentence in _SENTENCE_SPLIT_RE.split(line.strip()):
        if raw in sentence:
            return sentence.strip()
    return line.strip()


def describe_unmatched(detail: dict, width: int = 120) -> str:
    """One alert line: the value and the article text around it."""
    raw, sentence = str(detail.get("raw", "")), str(detail.get("sentence", ""))
    if len(sentence) > width:
        at = max(sentence.find(raw), 0)
        start = max(0, min(at - width // 2, len(sentence) - width))
        sentence = ("…" if start else "") + sentence[start : start + width].strip() + (
            "…" if start + width < len(sentence) else ""
        )
    return f'number "{raw}" not in the facts: "{sentence}"' if sentence else f'number "{raw}" not in the facts'



def _numeric_performance_claim(sentence: str, term_spans: list[tuple[str, ...]]) -> bool:
    """True when ``sentence`` states a numeric performance/marketing claim.

    A claim is a number within :data:`_COMPANY_CLAIM_DISTANCE` tokens of a
    comparison term ("12 percent higher", "20 percent smaller than before"), one
    of those terms followed by "than" with a number anywhere ("46 percent faster
    than Steam"), or a bare multiplier ("2x", "3 times"). A sentence with no
    number, or with no such term near a number, is left alone.
    """
    tokens = re.findall(r"[a-z0-9]+", sentence.lower())
    if not any(any(char.isdigit() for char in token) for token in tokens):
        return False
    if _MULTIPLIER_RE.search(_EVENT_COUNT_RE.sub(" ", sentence)):
        return True
    number_at = [
        index for index, token in enumerate(tokens) if any(char.isdigit() for char in token)
    ]
    for span in term_spans:
        words = " ".join(span)
        if re.search(rf"\b{re.escape(words)}\s+than\b", sentence.lower()):
            return True
        width = len(span)
        for start in range(len(tokens) - width + 1):
            if tuple(tokens[start : start + width]) != span:
                continue
            low, high = start - _COMPANY_CLAIM_DISTANCE, start + width - 1 + _COMPANY_CLAIM_DISTANCE
            if any(low <= index <= high for index in number_at):
                return True
    return False


def _company_claim_check(article: Any, config: dict) -> list[str]:
    """Sentences with a number near a comparison term but no attribution.

    Deterministic and model-independent: a numeric performance or marketing
    claim must carry an attribution cue naming a source in the same sentence
    ("Epic says", "according to Digital Foundry", "in a blog post"), or the
    sentence is unsupported with the reason "unattributed performance claim". A
    number must sit within three tokens of a comparison term (or the term must
    read "… than" with a number present): a bare qualifier, date, price, version
    number or count is not a performance claim and is left alone.
    """
    terms = tuple(config.get("company_claim_terms") or DEFAULT_COMPANY_CLAIM_TERMS)
    if not terms:
        return []
    term_spans = [tuple(str(term).lower().split()) for term in terms if str(term).strip()]
    _front, body = _split_front_matter(_as_text(article))
    flagged: list[str] = []
    for line in body.splitlines():
        line = re.sub(r"^\s*#{1,6}\s*", "", line).strip()
        if not line:
            continue
        for sentence in _SENTENCE_SPLIT_RE.split(line):
            sentence = sentence.strip()
            if not sentence or not re.search(r"\d", sentence):
                continue
            if not _numeric_performance_claim(sentence, term_spans):
                continue
            if _CLAIM_CUE_RE.search(sentence) or _CLAIM_LEAD_RE.search(sentence):
                continue
            flagged.append(sentence)
    return flagged


# --- outlet names ----------------------------------------------------------------
#
# The site states facts in its own voice and lists its outlets once, in the front
# matter ``sources``: no body sentence says "<outlet> reports ...", "according to
# <outlet>" or which outlets covered the story. The same check backs the publish
# gate (``gates.outlet_name_failures``); here the flagged sentences go to the one
# repair pass, each with its reason.

OUTLET_NAME_REASON = (
    "names the outlet {outlets}; state the fact directly with no outlet name (outlets "
    "belong only in the front matter sources), or delete the sentence if it only says "
    "what an outlet covered"
)


def outlet_mention_check(article: Any, facts: dict) -> list[dict]:
    """Body sentences that name a source outlet, each with its repair reason."""
    _front, body = _split_front_matter(_as_text(article))
    return [
        {
            "clause": mention["sentence"],
            "reason": OUTLET_NAME_REASON.format(outlets=", ".join(map(repr, mention["outlets"]))),
        }
        for mention in gates.outlet_mentions(body, facts)
    ]


#: Overlap is flagged well before the publish gate's limit, because one repair may not fix every sentence.
OVERLAP_MARGIN = 0.75
OVERLAP_REASON = (
    "copies {count} run(s) of {ngram} or more words from the sources; rewrite it in your own "
    "words, keeping every figure, date and name"
)


def overlap_check(article: Any, source_texts: list[str] | None) -> list[dict]:
    """Sentences that copy source wording, so the repair rewrites them before the overlap gate.

    Only an article over the publish gate's own limit is flagged. Below the limit the gate
    passes the article, so a flag there would fail a draft the gate allows whenever the one
    repair is rejected (for example for dropping a speaker's attribution). Over the limit,
    the flagged sentences are those that bring the overlap under ``OVERLAP_MARGIN`` of it.
    """
    if not source_texts:
        return []
    settings = gates.load_gates_config().get("overlap") or gates.DEFAULT_GATES["overlap"]
    ngram, limit = int(settings["ngram"]), float(settings["max_ratio"])
    _front, body = _split_front_matter(_as_text(article))
    if gates.overlap_ratio(body, source_texts, ngram) <= limit:
        return []
    return [
        {"clause": item["sentence"], "reason": OVERLAP_REASON.format(count=item["copied"], ngram=ngram)}
        for item in gates.overlap_sentences(body, source_texts, ngram, limit * OVERLAP_MARGIN)
    ]


REPEATED_FACT_REASON = (
    "states {fact} again after it was already given; delete this sentence, or cut the repeated "
    "date or number and keep every other fact"
)
NEAR_DUPLICATE_REASON = "restates an earlier sentence; delete this one and keep the earlier sentence"


def repetition_check(article: Any) -> list[dict]:
    """Repeated dates and near-duplicate sentences, flagged so the repair cuts them before the gates."""
    settings = gates.load_gates_config()
    defaults = gates.DEFAULT_GATES
    _front, body = _split_front_matter(_as_text(article))
    issues: list[dict] = []
    if settings.get("check_repeated_facts", defaults["check_repeated_facts"]):
        name_text = _front  # title and entities: a product number in them is a name, not a repeated fact
        limit = int(settings.get("max_repeat_tokens", defaults["max_repeat_tokens"]))
        issues += [
            {"clause": item["sentence"], "reason": REPEATED_FACT_REASON.format(fact=item["fact"])}
            for item in gates.repeated_fact_sentences(body, limit, name_text=name_text)
        ]
    if settings.get("check_near_duplicate_sentences", defaults["check_near_duplicate_sentences"]):
        threshold = float(settings.get("near_duplicate_threshold", defaults["near_duplicate_threshold"]))
        issues += [
            {"clause": item["sentence"], "reason": NEAR_DUPLICATE_REASON}
            for item in gates.near_duplicate_sentences(body, threshold)
        ]
    return issues


def _clause_key(text: object) -> str:
    return _fold(text).rstrip(" .!?")


# --- stage -------------------------------------------------------------------


def verify(
    article: Any,
    facts: Any,
    *,
    run_state: RunState | None = None,
    generate: Callable[..., Generation] = default_generate,
    prompt: str | None = None,
    report_dir: str | Path = DEFAULT_REPORT_DIR,
    verify_config: dict | None = None,
    source_texts: list[str] | None = None,
    config_path: str | Path = DEFAULT_CONFIG_PATH,
    id: str | None = None,
    repair: dict | None = None,
    **kwargs: Any,
) -> VerifyReport:
    """Independently verify ``article`` against the facts sheet and report.

    Raises :class:`MissingWriterFamilyError` or :class:`SkipRun` from the
    family guard before any provider is called; otherwise returns a
    :class:`VerifyReport` (never raises on a failed check). ``repair`` records
    that a repair pass produced ``article`` (or None when there was none); it is
    echoed into the report but never sent to the verifier.
    """
    sheet = _load_facts(facts)
    story_id = re.sub(r"[^0-9A-Za-z._-]", "-", str(id or sheet.get("id") or "unnamed"))
    writer_family = run_state.writer_family if run_state is not None else None
    # Every family that wrote this article: the original draft and, after a
    # repair, the repair. ``writer_family`` above is the last entry (the family
    # of the text being verified); fall back to it when a run state predates the
    # writer-history tracking.
    writer_families = getattr(run_state, "writer_families", None) if run_state is not None else None
    writer_families = list(writer_families) if writer_families else ([writer_family] if writer_family else [])

    config = verify_config if verify_config is not None else load_verify_config(config_path)
    generation, model_result = _model_check(
        article,
        sheet,
        run_state=run_state,
        generate=generate,
        prompt=prompt,
        relative_time_words=config.get("relative_time_words", DEFAULT_RELATIVE_TIME_WORDS),
        **kwargs,
    )

    code_result = code_check(article, sheet, config)
    company_claim_issues = _company_claim_check(article, config)
    outlet_issues = outlet_mention_check(article, sheet) + overlap_check(article, source_texts) + repetition_check(article)
    duplicate_sources = find_sources_heading(article)

    # A sentence a code check flagged keeps the code check's wording, which
    # carries a reason for the repair prompt; the model's copy of it is dropped.
    outlet_keys = {_clause_key(issue["clause"]) for issue in outlet_issues}
    for key in ("unsupported_clauses", "unsupported_claims"):
        model_result[key] = [
            clause for clause in model_result[key] if _clause_key(clause) not in outlet_keys
        ]
    unsupported = _dedupe(
        list(model_result["unsupported_clauses"])
        + list(model_result["unsupported_claims"])
        + list(model_result["rumors_stated_as_fact"])
        + list(model_result["unsupported_regional"])
        + list(model_result["costs_described_as_received"])
        + list(model_result["invented_labels"])
        + list(model_result["category_claims"])
        + list(company_claim_issues)
        + [issue["clause"] for issue in outlet_issues]
    )
    passed = bool(
        model_result["ok"]
        and code_result["ok"]
        and duplicate_sources is None
        and not company_claim_issues
        and not outlet_issues
    )
    if model_result["error"] is not None:
        # The model could not produce a usable verdict at all: truncated,
        # empty, non-JSON, schema-invalid, or missing/unknown fact ids.
        failure_reason = "verifier_output_invalid"
    elif not passed:
        # The model produced a valid verdict but found something wrong with the
        # article (unsupported clauses, code-check mismatch, duplicate Sources).
        failure_reason = "article_rejected"
    else:
        failure_reason = None
    unsupported_detail = list(model_result["unsupported_detail"]) + outlet_issues
    unsupported_detail += _list_flag_details(model_result, unsupported_detail)
    report = VerifyReport(
        id=story_id,
        passed=passed,
        writer_family=writer_family,
        writer_families=writer_families,
        verifier_family=generation.family,
        verifier_provider=generation.provider,
        verifier_model=generation.model,
        unsupported=unsupported,
        unsupported_detail=unsupported_detail,
        unmatched_numbers=code_result["unmatched"],
        unmatched_detail=code_result.get("unmatched_detail", []),
        notes=model_result["notes"],
        model_sentences=model_result["clauses"],
        error=model_result["error"],
        duplicate_sources=duplicate_sources,
        failure_reason=failure_reason,
        finish_reason=generation.finish_reason,
        token_usage=generation.usage,
        raw_response=_raw_response(generation),
        repair=repair,
    )
    _write_report(report_dir, story_id, report.to_dict())
    if report.passed:
        logger.info("verify passed: id=%s (%d value(s) checked)", story_id, code_result["checked"])
    else:
        logger.warning(
            "verify failed: id=%s failure_reason=%s unsupported=%d unmatched=%d "
            "duplicate_sources=%s error=%s",
            story_id, failure_reason, len(unsupported), len(code_result["unmatched"]),
            duplicate_sources, report.error,
        )
    return report


def _raw_response(generation: Generation) -> Any:
    """Return the provider's raw response for the report, if one is available."""
    if generation.raw is not None:
        return generation.raw
    if isinstance(generation.value, str):
        return generation.value
    return None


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


def _write_report(report_dir: str | Path, story_id: str, data: dict) -> Path:
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / f"verify-{story_id}.json"
    # A repair re-verifies and would overwrite what the first pass flagged, the
    # one report that says why a draft was rejected: keep it beside the latest.
    first = report_dir / f"verify-{story_id}-first.json"
    if path.is_file() and not first.exists():
        try:
            first.write_bytes(path.read_bytes())
        except OSError:
            pass
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def _as_text(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, indent=2, ensure_ascii=False)


__all__ = [
    "DEFAULT_COMPANY_CLAIM_TERMS",
    "DEFAULT_REPORT_DIR",
    "VERIFIER_SCHEMA",
    "VerifyReport",
    "build_prompt",
    "code_check",
    "extract_values",
    "find_sources_heading",
    "load_verify_config",
    "verify",
]