"""Writer stage: turn a verified facts sheet into an article draft.

PLAN.md principle 3 ("facts first"): the writer sees only the verified facts
sheet, never the source articles' prose. The prompt lives in
``prompts/writer.md`` with a ``{{facts_sheet}}`` placeholder; this module
substitutes the sheet and calls the ``writer`` role via
:func:`providers.generate`. ``run_state`` is required so the writer's actual
model family is recorded on the shared :class:`RunState` for the verifier's
fail-closed guard (PLAN.md principle 4).

Anything that looks like gathered source material (a ``text`` or
``gathered_at`` field) is rejected with :class:`WriterInputError` instead of
being sent to the model.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from gates import SENTENCE_SPLIT_RE, _content_words, _count_words, find_leaks
from providers import (
    Generation,
    RunState,
    estimate_prompt_tokens,
    generate as default_generate,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPT_PATH = PROJECT_ROOT / "prompts" / "writer.md"
DEFAULT_REPAIR_PROMPT_PATH = PROJECT_ROOT / "prompts" / "writer-repair.md"
DEFAULT_LENGTHEN_PROMPT_PATH = PROJECT_ROOT / "prompts" / "writer-lengthen.md"
FACTS_SHEET_TOKEN = "{{facts_sheet}}"
ARTICLE_TOKEN = "{{article}}"
UNSUPPORTED_CLAUSES_TOKEN = "{{unsupported_clauses}}"

# Fields that only exist on gathered source material. The writer must never
# receive them (PLAN.md principle 3).
SOURCE_PROSE_KEYS = frozenset({"text", "gathered_at"})

#: Absolute calendar dates the writer may copy verbatim: ISO (2026-10-14) and
#: month-name forms ("October 14, 2026"). The facts stage absolutizes relative
#: time before a claim is kept, so anything found here is already a calendar date.
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
_MONTH_DATE_RE = re.compile(
    r"\b(?:" + "|".join(_MONTH_NAMES) + r")\s+\d{1,2},\s+\d{4}\b"
)

#: The only per-claim fields the writer needs. Everything else on a claim
#: (``source_urls``, ``confidence``, ``versions``) is pipeline detail: the merged
#: ``value`` already carries every source's wording, rule 15 forbids printing a
#: confidence, and the front matter sources are copied from ``sources`` below.
_CLAIM_FIELDS = ("claim", "value", "kind", "origin", "affiliation")


class WriterInputError(Exception):
    """The writer was handed gathered source material instead of a facts sheet."""


def _absolute_dates(text: Any) -> list[str]:
    """Calendar dates named in ``text``, in order, without duplicates."""
    raw = str(text or "")
    found: list[str] = []
    for match in _ISO_DATE_RE.finditer(raw):
        found.append(match.group(0))
    for match in _MONTH_DATE_RE.finditer(raw):
        found.append(match.group(0))
    seen: set[str] = set()
    unique: list[str] = []
    for date in found:
        if date not in seen:
            seen.add(date)
            unique.append(date)
    return unique


def _outlet_names(sources: Any) -> set[str]:
    """Folded display names of the sheet's sources (the outlets)."""
    names: set[str] = set()
    for source in sources if isinstance(sources, list) else []:
        if isinstance(source, dict):
            name = source.get("source_name") or source.get("name")
            if isinstance(name, str) and name.strip():
                names.add(name.strip().lower())
    return names


def _origin_is_outlet(claim: dict, outlets: set[str]) -> bool:
    """True when a claim's origin is a news outlet, not a person or company."""
    origin = str(claim.get("origin") or "").strip().lower()
    return str(claim.get("speaker_type") or "").lower() == "outlet" or origin in outlets


def _writer_usable(claim: Any, outlets: set[str]) -> bool:
    """False for a claim the writer could only state by naming an outlet.

    The site writes in its own voice and never names an outlet in the text, so an
    opinion or statement that belongs to an outlet, or an opinion with no named
    origin, has no speaker to credit and is left out of the writer's sheet.
    """
    if not isinstance(claim, dict):
        return True
    kind = str(claim.get("kind") or "").lower()
    origin = str(claim.get("origin") or "").strip().lower()
    if kind == "opinion" and (not origin or origin == "unstated" or _origin_is_outlet(claim, outlets)):
        return False
    return not (kind == "statement" and _origin_is_outlet(claim, outlets))


def _writer_claim(claim: Any, outlets: set[str] = frozenset()) -> Any:
    """Reduce one claim to the fields the writer uses."""
    if not isinstance(claim, dict):
        return claim
    reduced: dict[str, Any] = {field: claim.get(field, "") for field in _CLAIM_FIELDS}
    if _origin_is_outlet(claim, outlets):
        # An outlet is not a speaker: the claim is stated directly, with no origin to name.
        reduced["origin"] = "unstated"
    # The central flag is what the writer leads with, so it is always present.
    reduced["central"] = bool(claim.get("central"))
    dates = _absolute_dates(claim.get("value")) or _absolute_dates(claim.get("claim"))
    if dates:
        reduced["dates"] = dates
    return reduced


def writer_view(facts: Any) -> Any:
    """A compact, writer-only view of a facts sheet.

    Keeps what the writer needs: ``generated_at`` (rule 64: the ``pubDate``), the
    front-matter ``sources`` (name + url, rule 68) and each claim's text, value,
    kind, origin, affiliation, the central flag and any absolute dates it names.
    No claim lists the outlets that reported it: the writer states facts in the
    site's own voice and never names an outlet in the text. Claims it could only
    state by naming an outlet (see :func:`_writer_usable`) are left out.
    Drops pipeline detail the writer never uses: coherence, grounding,
    confirmation internals, ``origins_downgraded`` diagnostics, ``extractor``,
    ``fingerprint``, ``confidence`` and the per-source ``versions``/``source_urls``.
    A non-dict sheet (or a pre-rendered string) is returned unchanged.
    """
    if not isinstance(facts, dict):
        return facts
    view: dict[str, Any] = {}
    if facts.get("generated_at"):
        view["generated_at"] = facts["generated_at"]
    sources = facts.get("sources")
    if isinstance(sources, list):
        view["sources"] = [
            {
                "name": source.get("source_name") or source.get("name"),
                "url": source.get("link") or source.get("url"),
            }
            for source in sources
            if isinstance(source, dict)
        ]
    claims = facts.get("claims")
    if isinstance(claims, list):
        # A trusted outlet's own work is credited to it, so its claims keep their origin.
        outlets = _outlet_names(sources) - {trusted_outlet_name(facts).lower()}
        view["claims"] = [
            _writer_claim(claim, outlets) for claim in claims if _writer_usable(claim, outlets)
        ]
    note = single_origin_note(facts)
    if note:
        view["single_origin_note"] = note
    note = trusted_outlet_note(facts)
    if note:
        view["trusted_outlet_note"] = note
    return view


def trusted_outlet_name(facts: object) -> str:
    """The outlet whose own first-hand work confirmed the story (rule ``trusted-outlet``), or ""."""
    confirmation = facts.get("confirmation") if isinstance(facts, dict) else None
    if not isinstance(confirmation, dict) or confirmation.get("rule") != "trusted-outlet":
        return ""
    return str((confirmation.get("trusted_outlet") or {}).get("outlet") or "").strip()


def trusted_outlet_note(facts: dict) -> str:
    """How the writer credits a trusted outlet's own interview, testing or match results, or ""."""
    outlet = trusted_outlet_name(facts)
    if not outlet:
        return ""
    trusted = facts["confirmation"].get("trusted_outlet") or {}
    area = trusted.get("area")
    speaker = str(trusted.get("speaker") or "").strip()
    if area == "interviews" and speaker:
        return (
            f"The central fact comes from {speaker}'s interview with {outlet}. Write it as {speaker}'s "
            f"words and credit the interview once (\"{speaker} told {outlet}\"). Do not call it confirmed "
            "beyond what was said."
        )
    if area == "own_tests":
        return (
            f"The central figures are {outlet}'s own testing. Credit them to {outlet} once "
            f"(\"in {outlet}'s testing\") and never present them as official figures."
        )
    if area == "match_results":
        return f"The match results are as recorded by {outlet}; you may credit {outlet} once."
    return ""


def single_origin_note(facts: dict) -> str:
    """The instruction a single-origin story adds to the writer's facts, or "".

    One named origin is reported by several outlets; nothing independent backs
    it. The note rides in the facts view, not the static prompt, so the prompt
    keeps its Groq size budget and only these stories pay for the extra tokens.
    """
    confirmation = facts.get("confirmation") if isinstance(facts, dict) else None
    if not isinstance(confirmation, dict) or confirmation.get("rule") != "single-origin":
        return ""
    origin = confirmation.get("single_origin") or {}
    speaker = str(origin.get("speaker") or "").strip()
    if not speaker:
        return ""
    return (
        f"This story rests on one named source, {speaker}, and nothing independent confirms it. "
        f"Write the claim marked central, and every other claim whose origin is {speaker}, as "
        f"{speaker}'s statement in the same sentence (\"{speaker} said ...\", \"according to "
        f"{speaker}\"). Open by naming {speaker}. Never credit {speaker} with any other claim: "
        "state it by its own kind and origin, directly when its origin is unstated. Do not name "
        "any outlet. Do not call the story confirmed."
    )


def load_template(path: str | Path = DEFAULT_PROMPT_PATH) -> str:
    path = Path(path)
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"writer prompt not found: {path}") from exc


def _reject_source_prose(value: Any, where: str) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in SOURCE_PROSE_KEYS:
                raise WriterInputError(
                    f"refusing to build the writer prompt: {where}.{key} looks like "
                    "gathered source material. The writer receives only a facts "
                    "sheet (PLAN.md principle 3)."
                )
            _reject_source_prose(item, f"{where}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_source_prose(item, f"{where}[{index}]")


def build_prompt(
    facts: Any,
    *,
    template: str | None = None,
    template_path: str | Path = DEFAULT_PROMPT_PATH,
) -> str:
    """Load the prompt template and substitute the compact facts-sheet view."""
    _reject_source_prose(facts, "facts")
    if template is None:
        template = load_template(template_path)
    if FACTS_SHEET_TOKEN not in template:
        raise ValueError(f"prompt template has no {FACTS_SHEET_TOKEN} placeholder: {template_path}")
    sheet = (
        facts
        if isinstance(facts, str)
        else json.dumps(writer_view(facts), indent=2, ensure_ascii=False)
    )
    return template.replace(FACTS_SHEET_TOKEN, sheet)


#: The trimmed writer prompt aims under this many tokens, leaving the Groq
#: fallback room for its output minimum inside the provider's TPM limit.
WRITER_FALLBACK_TOKEN_BUDGET = 4300

#: Which claims the trimmed prompt keeps first. Central claims never drop.
_FALLBACK_KIND_PRIORITY = {
    "confirmed": 4,
    "statement": 4,
    "reported": 3,
    "estimate": 2,
    "opinion": 1,
    "rumor": 1,
}


#: The trimmed prompt must keep at least this many usable claims (any kind but rumor/opinion),
#: the same floor as ``readiness.min_claims``. Below it the fallback writer would have to pad a
#: 200-word article from a few facts, so no trimmed prompt is offered: the fallback model then
#: refuses the full prompt, every writer fails, and the run is skipped (the breaker is untouched)
#: to be retried when the primary writer is back.
WRITER_FALLBACK_MIN_CLAIMS = 6

_UNUSABLE_KINDS = ("rumor", "opinion")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _claim_text(claim: dict) -> str:
    return str(claim.get("value") or claim.get("claim") or "")


def _restates(smaller: dict, larger: dict) -> bool:
    """True when ``smaller`` says nothing ``larger`` does not: every content word and every number
    of it appears in ``larger``. Conservative on purpose: "biggest launch in PlayStation history"
    and "biggest launch in gaming history" differ by a word, so both stay."""
    small_words = _content_words(_claim_text(smaller))
    if not small_words:
        return False
    large_text = _claim_text(larger)
    return small_words <= _content_words(large_text) and set(_NUMBER_RE.findall(_claim_text(smaller))) <= set(
        _NUMBER_RE.findall(large_text)
    )


def _drop_restated(claims: list[dict]) -> list[dict]:
    """``claims`` (best first) without the non-central claims a higher-ranked kept claim already states.

    Only an earlier (higher-ranked) claim can cover a later one, so trimming, which drops from the
    end, can never remove a covering claim while keeping nothing of what it said.
    """
    kept: list[dict] = []
    for claim in claims:
        if not claim.get("central") and any(_restates(claim, other) for other in kept):
            continue
        kept.append(claim)
    return kept


def _fallback_claim_score(claim: dict, entities: set[str]) -> int:
    """How important ``claim`` is to the trimmed writer prompt."""
    score = _FALLBACK_KIND_PRIORITY.get(str(claim.get("kind") or "").lower(), 2)
    if claim.get("central"):
        score += 10
    text = _fold(f"{claim.get('claim') or ''} {claim.get('value') or ''}")
    if any(entity and entity in text for entity in entities):
        score += 2
    return score


def build_fallback_prompt(
    facts: Any,
    *,
    primary: str | None = None,
    template: str | None = None,
    template_path: str | Path = DEFAULT_PROMPT_PATH,
    budget: float = WRITER_FALLBACK_TOKEN_BUDGET,
) -> str:
    """The writer prompt with low-priority claims dropped to fit ``budget``.

    Only used when the primary prompt is too large for a provider's TPM limit.
    The primary prompt itself is never changed. Identical values are deduped
    first, then claims are ranked central > gate-needed entities >
    confirmed/statement > reported > estimate > opinion/rumor. The source list
    and single-origin note stay; central claims are never dropped. A claim that
    a higher-ranked kept claim already states (all its words and numbers) is
    dropped first. When fewer than :data:`WRITER_FALLBACK_MIN_CLAIMS` usable
    claims would fit, ``primary`` is returned: no trimmed prompt is offered.
    """
    primary = primary if primary is not None else build_prompt(
        facts, template=template, template_path=template_path
    )
    if estimate_prompt_tokens(primary) <= budget:
        return primary
    if not isinstance(facts, dict) or not isinstance(facts.get("claims"), list):
        return primary
    claims = [claim for claim in facts["claims"] if isinstance(claim, dict)]
    if not claims:
        return primary
    entities = {
        _fold(str(entity)) for entity in facts.get("entities") or [] if str(entity).strip()
    }
    deduped: dict[str, tuple[int, int, dict]] = {}
    for index, claim in enumerate(claims):
        key = _fold(str(claim.get("value") or claim.get("claim") or "")) or f"__{index}"
        score = _fallback_claim_score(claim, entities)
        if key not in deduped or score > deduped[key][0]:
            deduped[key] = (score, index, claim)
    kept = [
        claim
        for _, _, claim in sorted(
            deduped.values(), key=lambda item: (-item[0], item[1])
        )
    ]
    restated = len(kept)
    kept = _drop_restated(kept)
    restated -= len(kept)
    removed = 0
    text = primary
    while True:
        text = build_prompt({**facts, "claims": kept}, template=template, template_path=template_path)
        if estimate_prompt_tokens(text) <= budget:
            break
        droppable = [index for index, claim in enumerate(kept) if not claim.get("central")]
        if not droppable:
            break
        kept.pop(droppable[-1])
        removed += 1
    usable = sum(1 for claim in kept if str(claim.get("kind") or "").lower() not in _UNUSABLE_KINDS)
    if usable < WRITER_FALLBACK_MIN_CLAIMS:
        logger.warning(
            "writer prompt not trimmed: only %d usable claim(s) fit %d tokens (minimum %d); "
            "no fallback writer gets a starved facts sheet",
            usable, budget, WRITER_FALLBACK_MIN_CLAIMS,
        )
        return primary
    if removed or restated:
        logger.info(
            "writer prompt trimmed: %d claim(s) dropped to fit %d tokens, %d restating a kept claim",
            removed, budget, restated,
        )
    return text


def _numbered_facts(facts: Any) -> str:
    """Render a facts sheet with claims numbered F1, F2, ... for the repair prompt."""
    if not isinstance(facts, dict):
        return facts if isinstance(facts, str) else json.dumps(facts, indent=2, ensure_ascii=False)
    claims = facts.get("claims")
    if not isinstance(claims, list) or not claims:
        return json.dumps(facts, indent=2, ensure_ascii=False)
    lines: list[str] = []
    for index, claim in enumerate(claims, start=1):
        text = str(claim.get("claim", "")).strip()
        value = str(claim.get("value", "")).strip()
        lines.append(f"F{index}: {text!r}" + (f" (value: {value!r})" if value else ""))
    return "\n".join(lines)


def _clause_parts(entry: Any) -> tuple[str, str]:
    """Split a flagged-clause entry into ``(clause, reason)``; both may be empty."""
    if isinstance(entry, dict):
        return str(entry.get("clause") or "").strip(), str(entry.get("reason") or "").strip()
    if isinstance(entry, (tuple, list)) and len(entry) >= 2:
        return str(entry[0]).strip(), str(entry[1]).strip()
    return str(entry or "").strip(), ""


def _clause_line(entry: Any) -> str:
    """One ``- <clause>`` line for the repair prompt, with its reason when given."""
    clause, reason = _clause_parts(entry)
    if not clause:
        return ""
    return f"- {clause}" + (f" (flagged because: {reason})" if reason else "")


def _clause_lines_for_repair(article: Any, unsupported_clauses: list[Any]) -> list[str]:
    """The ``- <clause>`` lines for the repair prompt, dependents included.

    The verifier flags sentences; a sentence right after a flagged one that
    leans on it ("Beside this prediction, …") is unsupported too once the
    flagged sentence goes, so it is added to the flagged set here and shown to
    the writer as ``rewrite or delete``. A dependent already listed is not
    repeated.
    """
    clauses = list(unsupported_clauses or [])
    entries: list[Any] = list(clauses)
    article_text = article if isinstance(article, str) else ""
    if article_text:
        sentences = _sentences(article_text)
        is_flagged = _flagged_flags(sentences, clauses)
        listed = {
            _fold(_clause_parts(entry)[0])
            for entry in clauses
            if _clause_parts(entry)[0]
        }
        for sentence in _dependent_sentences(article_text, is_flagged):
            if _fold(sentence) not in listed:
                entries.append({"clause": sentence, "reason": DEPENDENT_CLAUSE_REASON})
    return [line for line in (_clause_line(entry) for entry in entries) if line]


def build_repair_prompt(
    article: Any,
    unsupported_clauses: list[Any],
    facts: Any,
    *,
    template: str | None = None,
    template_path: str | Path = DEFAULT_REPAIR_PROMPT_PATH,
) -> str:
    """Load the repair template and substitute the article, clauses and facts sheet.

    Each flagged clause is a string, or a mapping with ``clause`` and ``reason``
    when the verifier recorded why it was flagged; the reason is shown to the
    writer so it knows what to fix rather than guessing.
    """
    _reject_source_prose(facts, "facts")
    if template is None:
        template = load_template(template_path)
    for token in (UNSUPPORTED_CLAUSES_TOKEN, ARTICLE_TOKEN, FACTS_SHEET_TOKEN):
        if token not in template:
            raise ValueError(f"repair prompt template has no {token} placeholder: {template_path}")
    clauses = "\n".join(_clause_lines_for_repair(article, unsupported_clauses)) or "- (none)"
    sheet = _numbered_facts(writer_view(facts))
    # Substitute the article last so its own text is never rescanned for tokens.
    text = template.replace(UNSUPPORTED_CLAUSES_TOKEN, clauses).replace(FACTS_SHEET_TOKEN, sheet)
    article_text = article if isinstance(article, str) else json.dumps(article, indent=2, ensure_ascii=False)
    return text.replace(ARTICLE_TOKEN, article_text)


def write(
    facts: Any,
    *,
    run_state: RunState,
    prompt: str | None = None,
    generate: Callable[..., Generation] = default_generate,
    prompt_path: str | Path = DEFAULT_PROMPT_PATH,
    **kwargs: Any,
) -> Generation:
    """Generate the draft and record the writer's family on ``run_state``."""
    if prompt is None:
        prompt = build_prompt(facts, template_path=prompt_path)
        fallback = build_fallback_prompt(
            facts, primary=prompt, template_path=prompt_path
        )
        if fallback != prompt:
            kwargs["fallback_prompt"] = fallback
    return generate("writer", prompt, run_state=run_state, **kwargs)


def repair(
    article: Any,
    unsupported_clauses: list[Any],
    facts: Any,
    *,
    run_state: RunState,
    prompt: str | None = None,
    generate: Callable[..., Generation] = default_generate,
    prompt_path: str | Path = DEFAULT_REPAIR_PROMPT_PATH,
    **kwargs: Any,
) -> Generation:
    """Ask the writer once to delete or re-ground the verifier's unsupported clauses."""
    if prompt is None:
        prompt = build_repair_prompt(article, unsupported_clauses, facts, template_path=prompt_path)
    return _restore_front_matter(article, generate("writer", prompt, run_state=run_state, **kwargs))


def _restore_front_matter(article: Any, reply: Generation) -> Generation:
    """Put the draft's front matter back on a repair that returned the body alone.

    A repair may not change the front matter, so leaving it out loses nothing the draft does
    not still hold; it made :func:`validate_repair` refuse a good repair (Mortal Shell 2,
    2026-12-26). A reply with any front matter of its own is left as it is, and checked.
    """
    if not isinstance(article, str) or not isinstance(reply.value, str):
        return reply
    front = article[: len(article) - len(_body_of_article(article))]
    if not front or not reply.value.strip() or reply.value.lstrip().startswith("---"):
        return reply
    return replace(reply, value=front.rstrip() + "\n\n" + reply.value.lstrip())


# --- lengthen pass ---------------------------------------------------------------
#
# A verified draft that only misses the publish gate's word floor gets one writer call
# that may add sentences stating facts the draft leaves out, and change nothing else.
# ``validate_lengthen`` holds it to that on the text; the verifier then checks every
# sentence again, so an added claim the facts do not support still fails the run.

#: The most words the lengthen pass may add beyond what the floor needs.
LENGTHEN_SLACK_WORDS = 60


def build_lengthen_prompt(
    article: str,
    facts: Any,
    *,
    words: int,
    min_words: int,
    template: str | None = None,
    template_path: str | Path = DEFAULT_LENGTHEN_PROMPT_PATH,
) -> str:
    """The lengthen prompt for ``article`` (``words`` long, needing ``min_words``)."""
    _reject_source_prose(facts, "facts")
    if template is None:
        template = load_template(template_path)
    for token in (ARTICLE_TOKEN, FACTS_SHEET_TOKEN):
        if token not in template:
            raise ValueError(f"lengthen prompt template has no {token} placeholder: {template_path}")
    text = (
        template.replace("{{words}}", str(words))
        .replace("{{min_words}}", str(min_words))
        .replace(FACTS_SHEET_TOKEN, _numbered_facts(writer_view(facts)))
    )
    # Substitute the article last so its own text is never rescanned for tokens.
    return text.replace(ARTICLE_TOKEN, str(article))


def lengthen(
    article: str,
    facts: Any,
    *,
    words: int,
    min_words: int,
    run_state: RunState,
    generate: Callable[..., Generation] = default_generate,
    prompt_path: str | Path = DEFAULT_LENGTHEN_PROMPT_PATH,
    **kwargs: Any,
) -> Generation:
    """Ask the writer once to add unused facts to a draft under the word floor."""
    prompt = build_lengthen_prompt(article, facts, words=words, min_words=min_words, template_path=prompt_path)
    return generate("writer", prompt, run_state=run_state, **kwargs)


def body_words(article: str) -> int:
    """The body's word count as the publish gate counts it."""
    return _count_words(_body_of_article(str(article or "")))


def validate_lengthen(original: str, lengthened: str, *, min_words: int) -> list[str]:
    """Every reason to refuse a lengthened draft; an empty list means it may be verified.

    The front matter is unchanged, every original sentence and heading is still there in
    the same order, no heading was added, the body now clears ``min_words`` and grew by at
    most :data:`LENGTHEN_SLACK_WORDS` beyond what that needed, and nothing of the facts
    sheet leaked.
    """
    original, lengthened = str(original or ""), str(lengthened or "")
    if not lengthened.strip():
        return ["lengthened draft is empty"]
    problems: list[str] = []
    if _front_matter_block(original) != _front_matter_block(lengthened):
        problems.append("lengthen changed the front matter")
    before, after = _body_of_article(original), _body_of_article(lengthened)
    if after.lstrip().startswith(("```", "# ")):
        problems.append("lengthened body opens with a code fence or an H1")
    kept = [_norm(sentence) for sentence in _sentences(before)]
    remaining = iter(_norm(sentence) for sentence in _sentences(after))
    missing = [sentence for sentence in kept if not any(sentence == other for other in remaining)]
    if missing:
        problems.append(f"lengthen changed or moved {len(missing)} existing sentence(s): {missing[0][:80]!r}")
    def headings(body: str) -> list[str]:
        return [_norm(line) for line in body.splitlines() if line.lstrip().startswith("#")]
    if headings(before) != headings(after):
        problems.append("lengthen added, removed or changed a heading")
    words_before, words_after = _count_words(before), _count_words(after)
    if words_after < min_words:
        problems.append(f"lengthened body has {words_after} words (min {min_words})")
    allowed = max(min_words - words_before, 0) + LENGTHEN_SLACK_WORDS
    if words_after - words_before > allowed:
        problems.append(f"lengthen added {words_after - words_before} words (at most {allowed})")
    problems.extend(f"lengthen leaked the facts sheet: {leak}" for leak in find_leaks(after))
    return problems


# --- surgical repair validation ----------------------------------------------
#
# The repair pass may delete or re-ground the clauses the verifier flagged and
# nothing else. ``validate_repair`` checks that promise on the text itself, so a
# repair that rewrites an untouched sentence, leaves a fragment or echoes the
# prompt's facts sheet is rejected before it costs a second verification call.

#: An added sentence must be a real sentence: at least this many words, opening
#: with a capital letter and closing with a terminal mark. This is what turns a
#: repair's leftover fragment into a rejection instead of a silent publish.
REPAIR_MIN_NEW_SENTENCE_WORDS = 6

#: The words a repair adds may not exceed the words it removes by more than
#: this, so a repair cannot smuggle an extra section into the article.
REPAIR_MAX_NET_ADDED_WORDS = 40

#: A source name: capitalized words with short connectors, so organization names
#: like "ASUS Republic of Gamers" or "Xbox Wire" are recognized as one source.
_NAME_WORD = r"[A-Z][\w.'\u2019&-]*"
_NAME_CONNECTOR = r"of|and|the|for|in|on|at|de|van"
_NAME = rf"{_NAME_WORD}(?:\s+(?:{_NAME_WORD}|{_NAME_CONNECTOR}))*"
#: "according to <Source>" and "<Source> states/says/claims/announced/..."
_ATTRIBUTION_LEAD_RE = re.compile(rf"(?i:according)\s+to\s+({_NAME})")
#: Reporting verbs that make the name before them the speaker. A replacement may change the verb
#: ("Szwed stated" -> "Szwed expressed"), so the list covers the common reporting verbs; a name
#: that is not followed by one ("Szwed's team ...") is not an attribution.
_REPORTING_VERBS = (
    "states|stated|state|says|said|say|claims|claimed|claim|"
    "announces|announced|announce|confirms|confirmed|confirm|reports|reported|report|"
    "reveals|revealed|reveal|adds|added|add|notes|noted|note|"
    "expresses|expressed|express|discusses|discussed|discuss|explains|explained|explain|"
    "tells|told|tell|describes|described|describe|argues|argued|argue|"
    "suggests|suggested|suggest|predicts|predicted|predict|warns|warned|warn|"
    "emphasizes|emphasized|emphasize|emphasises|emphasised|emphasise|"
    "acknowledges|acknowledged|acknowledge|admits|admitted|admit|denies|denied|deny|"
    "comments|commented|comment|mentions|mentioned|mention|writes|wrote|write|"
    "shares|shared|share|"
    r"points\s+out|pointed\s+out|point\s+out"
)
_ATTRIBUTION_VERB_RE = re.compile(rf"\b({_NAME})\s+(?:{_REPORTING_VERBS})\b")
#: A replacement also keeps its speaker as the subject of their own plan or finding: "Microsoft says it plans
#: to ..." -> "Microsoft intends to ...", "testing by StorageReview revealed" -> "StorageReview ran its own tests
#: and found ..." (both refused 2026-12-29). Read only on the replacement's side, so it demands nothing new of a repair.
_OWN_ACT_RE = re.compile(
    rf"\b({_NAME})\s+(?:(?:also|still)\s+)?(?:"
    r"(?:intends|intend|plans|plan|aims|aim|expects|expect|hopes|hope)\b"
    r"|(?:(?:ran|conducted|performed|did)\s+(?:[a-z]+\s+){1,4}and\s+)?(?:found|measured|recorded)\b)"
)
#: "<Source>, <role>, said": a short appositive between the name and the verb keeps the speaker
#: ("Aleksander Grøndal, executive producer of Arc Raiders, said ..."; ARC Raiders, 2026-12-02).
_ATTRIBUTION_APPOSITIVE_RE = re.compile(rf"\b({_NAME}),\s+[^,.;:!?]{{1,80}},\s+(?:{_REPORTING_VERBS})\b")
#: Last words too generic to identify a speaker on their own ("Games" in "Epic Games").
_GENERIC_NAME_WORDS = frozenset(
    {"games", "game", "studios", "studio", "entertainment", "interactive", "software",
     "inc", "group", "team", "company", "digital", "media", "labs", "productions"}
)
_HEADING_LINE_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_LIST_ITEM_LINE_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d{1,3}[.)])\s+")

#: A Markdown horizontal rule ("---", "***", "___", spaces allowed between). It
#: carries no fact: run 45796994430's fallback writer ended its body with a
#: stray "---", the repair rightly dropped it, and the validator rejected an
#: otherwise clean repair for "changing" that line.
_THEMATIC_BREAK_LINE_RE = re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$", re.MULTILINE)

#: Anaphoric openers, longest first so a multi-word marker is matched whole. A
#: sentence that opens with one of these leans on the sentence just before it,
#: so it cannot stand on its own once that sentence is removed.
ANAPHORIC_MARKERS = (
    "in addition to this", "beside this", "besides this", "following this",
    "in contrast", "as mentioned", "as noted", "the above", "additionally",
    "however", "this", "that", "these", "those", "such", "also",
    # a pronoun opener leans on the speaker named in the sentence before it ("He described ...")
    "he", "she", "they", "his", "her", "their",
)

#: The reason shown to the writer for each dependent sentence.
DEPENDENT_CLAUSE_REASON = (
    "follows a flagged sentence and refers back to it; rewrite or delete"
)


def _norm(text: str) -> str:
    """Whitespace-normalized text: the only tolerance a repair comparison allows."""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _fold(text: str) -> str:
    """Lowercased, quote- and dash-unified text for tolerant clause matching."""
    folded = str(text or "").casefold().replace("\u2019", "'").replace("\u2018", "'")
    for dash in ("\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
        folded = folded.replace(dash, "-")
    return _norm(folded)


#: An opening quotation mark: at the start or after a space or bracket, before a word ('27" screen' has none).
_QUOTE_OPEN_RE = re.compile(r"(?:(?<=^)|(?<=[\s(\[]))[\"\u201c](?=\S)")
_QUOTE_CLOSE_RE = re.compile(r"(?<=\S)[\"\u201d]")


def _split_outside_quotes(text: str) -> list[str]:
    """``text``'s sentences, keeping a quotation of several sentences whole.

    '"I believe it's fine if they all leave. As long as the men keep playing, you know?"' was cut after
    "leave.", and deleting the second half left a broken quote that said something else (Like a Dragon,
    2026-12-19). A quotation that is never closed on its line splits as before.
    """
    sentences: list[str] = []
    start = 0
    for match in SENTENCE_SPLIT_RE.finditer(text):
        if "\n" not in match.group(0):
            opened = list(_QUOTE_OPEN_RE.finditer(text[start : match.start()]))
            if opened and not _QUOTE_CLOSE_RE.search(text[start + opened[-1].end() : match.start()]):
                if _QUOTE_CLOSE_RE.search(text[match.end() :].split("\n", 1)[0]):
                    continue
        sentences.append(text[start : match.start()].strip())
        start = match.end()
    sentences.append(text[start:].strip())
    return [sentence for sentence in sentences if sentence]


def _sentences(text: str) -> list[str]:
    """Sentences of ``text``; front-matter lines count as sentences of their own."""
    return _split_outside_quotes(text or "")


def _paragraph_sentence_groups(text: str) -> list[list[str]]:
    """``text``'s sentences grouped by Markdown paragraph (blank-line separated).

    Flattening the groups reproduces :func:`_sentences`, but the group boundary
    is what lets :func:`_dependent_sentences` see which sentences share a
    paragraph, so a dependent sentence is only paired with its neighbour.
    """
    groups: list[list[str]] = []
    for chunk in re.split(r"\n\s*\n", str(text or "")):
        sentences = _split_outside_quotes(chunk)
        if sentences:
            groups.append(sentences)
    return groups


def _starts_with_anaphoric(sentence: str) -> bool:
    """True when ``sentence`` opens with one of :data:`ANAPHORIC_MARKERS`."""
    folded = _fold(sentence)
    if not folded:
        return False
    for marker in ANAPHORIC_MARKERS:
        if folded == marker:
            return True
        if folded.startswith(marker) and not folded[len(marker)].isalnum():
            return True
    return False


#: A flagged clause needs at least this many tokens to match a sentence fuzzily.
REPAIR_MIN_CLAUSE_TOKENS = 4
#: Share of a flagged clause's tokens a sentence must contain to be its source.
REPAIR_CLAUSE_OVERLAP = 0.8
#: A looser match still counts when that sentence stands clear of every other one by this margin
#: ("Women now make up around 40 percent ..." for "Yokoyama said that roughly 40 percent ... are now women").
REPAIR_CLAUSE_CLEAR_OVERLAP = 0.7
REPAIR_CLAUSE_CLEAR_MARGIN = 0.3


def _clause_tokens(text: str) -> tuple[str, ...]:
    """Lowercased, punctuation-free tokens of a clause or sentence."""
    return tuple(re.findall(r"[a-z0-9]+", _fold(text)))


def _flagged_flags(sentences: list[str], flagged_clauses: list[Any]) -> list[bool]:
    """Which of ``sentences`` carry a flagged clause.

    An exact folded match wins first. The verifier usually returns a paraphrase
    or a trimmed clause, so a clause that is not contained verbatim is mapped to
    the one sentence holding at least :data:`REPAIR_CLAUSE_OVERLAP` of its
    tokens (a clause needs :data:`REPAIR_MIN_CLAUSE_TOKENS` tokens to qualify).
    """
    folded_sentences = [_fold(sentence) for sentence in sentences]
    sentence_tokens = [set(_clause_tokens(sentence)) for sentence in sentences]
    is_flagged = [False] * len(sentences)
    for entry in flagged_clauses:
        folded = _fold(_clause_parts(entry)[0])
        if not folded:
            continue
        exact = [
            index for index, sentence in enumerate(folded_sentences) if folded in sentence
        ]
        if exact:
            for index in exact:
                is_flagged[index] = True
            continue
        tokens = set(_clause_tokens(folded))
        if len(tokens) < REPAIR_MIN_CLAUSE_TOKENS:
            continue
        best_index = 0
        best_score = 0.0
        runner_up = 0.0
        for index, candidate in enumerate(sentence_tokens):
            if not candidate:
                continue
            score = len(tokens & candidate) / len(tokens)
            if score > best_score:
                runner_up = best_score
                best_score = score
                best_index = index
            else:
                runner_up = max(runner_up, score)
        clear = best_score >= REPAIR_CLAUSE_CLEAR_OVERLAP and best_score - runner_up >= REPAIR_CLAUSE_CLEAR_MARGIN
        if sentences and (best_score >= REPAIR_CLAUSE_OVERLAP or clear):
            is_flagged[best_index] = True
    return is_flagged


def _dependent_sentences(text: str, is_flagged: list[bool]) -> list[str]:
    """Sentences, in order, that lean on a flagged sentence just before them.

    A sentence directly after a flagged one in the same paragraph that opens
    with an anaphoric marker ("This…", "Beside this…", "However…") cannot stand
    on its own once the flagged sentence goes, so it must be rewritten or
    deleted too. ``is_flagged`` is indexed like the flattened paragraph groups.
    """
    dependents: list[str] = []
    flat = 0
    for group in _paragraph_sentence_groups(text):
        for position in range(len(group) - 1):
            if is_flagged[flat + position] and _starts_with_anaphoric(group[position + 1]):
                dependents.append(group[position + 1])
        flat += len(group)
    return dependents


def _dependent_indices(text: str, is_flagged: list[bool]) -> set[int]:
    """Flat indices of :func:`_dependent_sentences`, for repair validation."""
    indices: set[int] = set()
    flat = 0
    for group in _paragraph_sentence_groups(text):
        for position in range(len(group) - 1):
            if is_flagged[flat + position] and _starts_with_anaphoric(group[position + 1]):
                indices.add(flat + position + 1)
        flat += len(group)
    return indices


def _removable_heading_indices(
    text: str, is_flagged: list[bool], dependents: set[int]
) -> set[int]:
    """Headings a repair may delete because their whole section is gone.

    A heading is removable only when every sentence of its section (until the
    next heading) is flagged or a dependent: the section would otherwise be
    left with no paragraph, so removing the heading keeps the article coherent.
    """
    groups = _paragraph_sentence_groups(text)
    starts: list[int] = []
    flat = 0
    for group in groups:
        starts.append(flat)
        flat += len(group)

    def is_heading(index: int) -> bool:
        group = groups[index]
        return len(group) == 1 and bool(
            _HEADING_LINE_RE.match(group[0]) or _LIST_ITEM_LINE_RE.match(group[0])
        )

    removable: set[int] = set()
    for index in range(len(groups)):
        if not is_heading(index):
            continue
        content: list[int] = []
        for following in range(index + 1, len(groups)):
            if is_heading(following):
                break
            content.extend(range(starts[following], starts[following] + len(groups[following])))
        if content and all(is_flagged[i] or i in dependents for i in content):
            removable.add(starts[index])
    return removable


#: Most of the body's sentences that code may delete from a draft; more than this and the article is not
#: worth saving by deletion (the writer or the gates decide).
DELETE_MAX_SHARE = 1 / 3


#: Share of a central claim's content words a sentence must carry to state it.
CENTRAL_SENTENCE_OVERLAP = 0.6
_CENTRAL_WORD_RE = re.compile(r"[a-z0-9]+")
_CENTRAL_STOPWORDS = frozenset(
    "a an and are as at be been by for from has have in into is it its of on or that the "
    "their this to was were will with".split()
)


def _central_words(text: object) -> set[str]:
    words = _CENTRAL_WORD_RE.findall(_fold(str(text or "")))
    return {word for word in words if word not in _CENTRAL_STOPWORDS}


def states_central_claim(sentence: object, central_values: list[Any] | None) -> bool:
    """True when ``sentence`` carries the story's central claim.

    It must hold at least :data:`CENTRAL_SENTENCE_OVERLAP` of the content words
    of one of ``central_values`` (the facts sheet's central claim), and at least
    three of them, so a passing mention of the game's name never qualifies.
    """
    words = _central_words(sentence)
    for value in central_values or []:
        target = _central_words(value)
        if len(target) < 3:
            continue
        shared = len(words & target)
        if shared >= 3 and shared / len(target) >= CENTRAL_SENTENCE_OVERLAP:
            return True
    return False


def central_claim_values(facts: Any) -> list[str]:
    """The central claim's value and claim text from a facts sheet."""
    values: list[str] = []
    for claim in (facts or {}).get("claims") or [] if isinstance(facts, dict) else []:
        if isinstance(claim, dict) and claim.get("central"):
            values.extend(str(claim.get(key) or "") for key in ("value", "claim") if claim.get(key))
    return values


def delete_flagged_sentences(
    article: str,
    clauses: list[Any],
    *,
    max_share: float = DELETE_MAX_SHARE,
    central_values: list[Any] | None = None,
) -> tuple[str, list[str]]:
    """Remove the sentences that carry a flagged clause, in code; return ``(article, removed sentences)``.

    This is a repair that only deletes, for a clause that should simply go (a rumor the story does not need).
    The front matter and every other sentence keep their exact wording and order, so the result passes
    :func:`validate_repair` against the draft it came from. A sentence that opens with an anaphoric marker
    ("This...", "However...") right after a removed one goes with it, and a heading whose whole section is
    removed goes too. The article is returned unchanged, with no removed sentences, when

    * no sentence carries a flagged clause;
    * the lead (the first sentence that is not a heading) is flagged: the story itself is in question;
    * a flagged sentence states the central claim (``central_values``, from the facts sheet): an article
      without its news is no article, so it fails instead (Halo / Warcraft, 2026-12-20: the headline
      sentence was cut and 119 words about other things were left);
    * more than ``max_share`` of the body's sentences would go (the lead is always kept, so never all of them).
    """
    text = str(article or "")
    body = _body_of_article(text)
    front = text[: len(text) - len(body)]
    groups = _paragraph_sentence_groups(body)
    flat = [sentence for group in groups for sentence in group]

    def is_heading(sentence: str) -> bool:
        return bool(_HEADING_LINE_RE.match(sentence))

    flags = [flagged and not is_heading(sentence) for flagged, sentence in zip(_flagged_flags(flat, clauses), flat)]
    if not any(flags):
        return text, []
    content = [index for index, sentence in enumerate(flat) if not is_heading(sentence)]
    if flags[content[0]]:
        return text, []
    if central_values and any(
        flagged and states_central_claim(sentence, central_values)
        for flagged, sentence in zip(flags, flat)
    ):
        return text, []
    dependents = _dependent_indices(body, flags)
    headings = _removable_heading_indices(body, flags, dependents)
    remove = {index for index, flagged in enumerate(flags) if flagged} | dependents | headings
    removed_content = [index for index in content if index in remove]
    if len(removed_content) / len(content) > max_share:
        return text, []

    rebuilt: list[str] = []
    removed: list[str] = []
    index = 0
    for group in groups:
        kept: list[str] = []
        for sentence in group:
            if index in remove:
                if not is_heading(sentence):
                    removed.append(sentence)
            else:
                kept.append(sentence)
            index += 1
        if kept:
            one_per_line = all(_LIST_ITEM_LINE_RE.match(sentence) or is_heading(sentence) for sentence in kept)
            rebuilt.append(("\n" if one_per_line else " ").join(kept))
    leading = re.match(r"\s*", body).group(0)
    trailing = "\n" if body.endswith("\n") else ""
    return front + leading + "\n\n".join(rebuilt) + trailing, removed


def _body_of_article(text: str) -> str:
    """The Markdown body of ``text`` with its front matter removed."""
    match = re.match(r"^---\r?\n.*?\r?\n---\r?\n?(.*)$", text or "", re.DOTALL)
    return match.group(1) if match else (text or "")


#: Text that ends in a relative clause's verb ("raiders who prefer "), so a name right after it is
#: that verb's object, not the speaker: in "raiders who prefer PvP said", the raiders said it.
#: "that Embark said" (no word between) and "which is what Nintendo said" keep the speaker.
_RELATIVE_CLAUSE_OBJECT_RE = re.compile(
    r"\b(?:who|that|which)\s+(?!(?:is|was|are|were|what)\b)[a-z]+(?:\s+[a-z]+){0,2}\s+$"
)


#: Sentence-initial pronouns the attribution patterns can mistake for a name.
_PRONOUN_SPEAKERS = frozenset({"he", "she", "they", "it", "we", "i", "you"})


def _attributions(sentence: str) -> set[str]:
    """Folded source names that ``sentence`` attributes its statement to."""
    found: set[str] = set()
    for pattern in (_ATTRIBUTION_LEAD_RE, _ATTRIBUTION_VERB_RE, _ATTRIBUTION_APPOSITIVE_RE):
        for match in pattern.finditer(sentence):
            if pattern is _ATTRIBUTION_VERB_RE and _RELATIVE_CLAUSE_OBJECT_RE.search(sentence[: match.start()]):
                continue
            name = _fold(match.group(1).strip(" \t.,:;"))
            # "She said ..." names no one: a replacement may swap the pronoun for the speaker's name.
            if name and name not in _PRONOUN_SPEAKERS:
                found.add(name)
    return found


def _own_acts(sentence: str) -> set[str]:
    """Folded names a replacement keeps as the subject of their own plan or finding."""
    return {_fold(match.group(1).strip(" \t.,:;")) for match in _OWN_ACT_RE.finditer(sentence)}


def _same_speaker(first: str, second: str) -> bool:
    """True when two folded speaker names are the same, or one is the other's distinctive surname.

    "mikołaj szwed" and "szwed" match. A single word matches only the last word of a longer name,
    must be at least three letters and must not be a generic word such as "games", so "Games" never
    stands in for "Epic Games" and a first name never stands in for a full name.
    """
    if first == second:
        return True
    a, b = first.split(), second.split()
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) != 1 or len(long) < 2:
        return False
    surname = short[0]
    return len(surname) >= 3 and surname not in _GENERIC_NAME_WORDS and long[-1] == surname


def _resemblance(first: str, second: str) -> float:
    a, b = _content_words(first), _content_words(second)
    return len(a & b) / len(a | b) if a | b else 0.0


def _own_outlets(article: str) -> set[str]:
    """Folded names of the outlets in the draft's front matter ``sources``."""
    front = article[: len(article) - len(_body_of_article(article))]
    block = re.search(r"^sources:[ \t]*\n((?:[ \t-].*\n?)*)", front.replace("\r\n", "\n"), re.M)
    return {_fold(name.strip(" \"'")) for name in re.findall(r"name:[ \t]*(.+)", block.group(1))} if block else set()


def _best_removal(sentence: str, pending: list[tuple[str, set[str]]]) -> int:
    """Index in ``pending`` of the removed sentence ``sentence`` most resembles (content-word overlap).

    A repair may delete one flagged sentence and rewrite the next one; pairing by position alone would
    check the rewrite against the deleted sentence's speaker (Where Winds Meet, 2026-12-04: "Into the Green
    is a new bamboo-forest campaign." was checked against the deleted "Emerald Light says ..."). Ties, and
    a sentence that resembles none, keep the earliest removal, as before.
    """
    words = _content_words(sentence)
    best_index, best_score = 0, -1.0
    for index, (removed, _sources) in enumerate(pending):
        other = _content_words(removed)
        union = words | other
        score = len(words & other) / len(union) if union else 0.0
        if score > best_score:
            best_index, best_score = index, score
    return best_index


#: Lowercase words that never open a name, so "the PlayStation 5 ..." found in
#: the original still does not excuse a lowercase sentence start.
_LOWERCASE_START_STOPWORDS = frozenset(
    "a an and as at but by for from he her his in it its of on or she that the "
    "their they this to we with".split()
)


def _starts_with_lowercase_name(words: list[str], original: str) -> bool:
    """True when a sentence opens with a name spelled in lowercase on purpose.

    "iPhone" and "eFootball" carry a capital inside the word; "id Software" is
    accepted when the original draft already wrote those two words verbatim
    (id Software / Perfect Dark, 2026-12-21: a correct repair was refused).
    """
    first = words[0]
    if any(char.isupper() for char in first[1:]):
        return True
    if first.lower() in _LOWERCASE_START_STOPWORDS or len(words) < 2:
        return False
    second = words[1].strip(".,;:!?\"'\u2019\u201d)")
    if not second or not second[0].isupper():
        return False
    return re.search(rf"(?<![\w]){re.escape(first)}\s+{re.escape(second)}\b", original) is not None


def _check_added_sentence(
    sentence: str,
    pending_sources: list[tuple[str, set[str]]],
    problems: list[str],
    original: str = "",
    replaced: list[str] | None = None,
    own_outlets: set[str] | None = None,
) -> None:
    """A sentence the original did not have must be a complete, attributed one.

    ``replaced`` holds the removed sentences a replacement already stands in for. One flagged
    sentence may become two, and the second must not be checked against another sentence's
    speaker (Halo, 2026-12-19: "Nolan has also worked as a co-writer" was refused for dropping
    Skydance). The verifier's speaker rule still checks every sentence of an accepted repair.
    """
    replaced = replaced if replaced is not None else []
    text = _norm(sentence)
    preview = text[:120]
    words = text.split()
    if len(words) < REPAIR_MIN_NEW_SENTENCE_WORDS:
        problems.append(
            f"added sentence has fewer than {REPAIR_MIN_NEW_SENTENCE_WORDS} words: {preview!r}"
        )
    elif not words[0][0].isupper() and not _starts_with_lowercase_name(words, original):
        problems.append(f"added sentence does not start with a capital letter: {preview!r}")
    elif not text.rstrip("\"')\u2019\u201d]").endswith((".", "!", "?")):
        problems.append(f"added sentence does not end with sentence punctuation: {preview!r}")
    if pending_sources:
        best = _best_removal(sentence, pending_sources)
        if max((_resemblance(sentence, done) for done in replaced), default=0.0) > _resemblance(
            sentence, pending_sources[best][0]
        ):
            return
        removed, sources = pending_sources.pop(best)
        replaced.append(removed)
        kept = _attributions(sentence) | _own_acts(sentence)
        # Outlets are never named in the body (prompts/repair.md rule 3), so dropping one is what was asked.
        sources = sources - (own_outlets or set())
        if sources and not any(_same_speaker(source, name) for source in sources for name in kept):
            problems.append(
                "replacement drops the attribution to "
                + ", ".join(sorted(sources))
                + f": {preview!r}"
            )


def _without_body_rules(text: str) -> tuple[str, int]:
    """``text`` with the horizontal rules of its body removed, and how many there were.

    The front matter's own ``---`` delimiters are left alone.
    """
    body = _body_of_article(text)
    front = text[: len(text) - len(body)]
    stripped, count = _THEMATIC_BREAK_LINE_RE.subn("", body)
    return front + stripped, count


def validate_repair(original: str, repaired: str, flagged_clauses: list[str]) -> list[str]:
    """Check a repaired draft against the draft it came from.

    Returns every rule the repair broke; an empty list means the repair may be
    verified. The repair pass may delete or re-ground the flagged clauses and
    nothing else, so:

    1. the body may not contain pipeline detail from the repair prompt (the
       facts-sheet heading, ``F1:`` lines, JSON keys, raw JSON);
    2. every unflagged sentence of ``original`` appears unchanged and in order,
       which also pins the front matter;
    3. every sentence the repair added is a complete sentence (``F1:`` scraps
       and clause fragments are rejected), and a replacement for an attributed
       flagged sentence still attributes the same source;
    4. no heading, list item or horizontal rule is added (a rule under a line
       would make it a heading); dropping a horizontal rule is fine, since it
       states nothing;
    5. the word count does not grow by more than
       :data:`REPAIR_MAX_NET_ADDED_WORDS` net words.

    A sentence that directly follows a flagged one in the same paragraph and
    opens with an anaphoric marker ("This…", "Beside this…", "However…") is a
    dependent: it must be rewritten or deleted too, and a heading whose whole
    section disappears with it may be removed. Such a paragraph or section
    being emptied and removed is accepted.
    """
    original, original_rules = _without_body_rules(str(original or ""))
    repaired, repaired_rules = _without_body_rules(str(repaired or ""))
    problems: list[str] = list(find_leaks(_body_of_article(repaired)))
    if repaired_rules > original_rules:
        problems.append("repair added a horizontal rule")

    original_sentences = _sentences(original)
    original_text = _norm(original)
    repaired_sentences = _sentences(repaired)
    original_norm = [_norm(sentence) for sentence in original_sentences]
    repaired_norm = [_norm(sentence) for sentence in repaired_sentences]
    is_flagged = _flagged_flags(original_sentences, flagged_clauses)
    original_set = set(original_norm)

    # A sentence that leans on a flagged sentence may not survive its removal:
    # treat it as flagged (so dropping it is allowed) and require it to change.
    # A heading whose whole section disappears goes with it.
    dependents = _dependent_indices(original, is_flagged)
    if dependents:
        for index in _removable_heading_indices(original, is_flagged, dependents):
            is_flagged[index] = True
        for index in dependents:
            is_flagged[index] = True

    # Rule 2: an unflagged sentence keeps its exact wording and its position.
    cursor = 0
    for index, sentence in enumerate(original_norm):
        if is_flagged[index]:
            continue
        found = next(
            (position for position in range(cursor, len(repaired_norm)) if repaired_norm[position] == sentence),
            None,
        )
        if found is None:
            problems.append(f"unflagged sentence was changed or dropped: {original_sentences[index]!r}")
        else:
            cursor = found + 1

    # Rules 3 and 4: walk both texts, pairing each removal with the additions
    # that follow it, so a replacement is checked against the sentence it stands
    # in for. Consecutive removals queue up in order, unattributed ones too, so
    # when two neighbouring sentences are both rewritten the first replacement is
    # paired with the first removal (ARC Raiders, 2026-12-01: "Testing exposed
    # problems..." was checked against the next sentence's "Embark Studios said").
    pending_sources: list[tuple[str, set[str]]] = []
    replaced: list[str] = []
    own_outlets = _own_outlets(original)
    original_pos = 0
    repaired_pos = 0
    while original_pos < len(original_norm) and repaired_pos < len(repaired_norm):
        if original_norm[original_pos] == repaired_norm[repaired_pos]:
            original_pos += 1
            repaired_pos += 1
            pending_sources = []
            replaced = []
            continue
        if original_norm[original_pos] not in repaired_norm[repaired_pos:]:
            sources = _attributions(original_sentences[original_pos]) if is_flagged[original_pos] else set()
            pending_sources.append((original_sentences[original_pos], sources))
            original_pos += 1
            continue
        if repaired_norm[repaired_pos] not in original_set:
            _check_added_sentence(
                repaired_sentences[repaired_pos], pending_sources, problems, original_text, replaced, own_outlets
            )
        repaired_pos += 1
    while repaired_pos < len(repaired_norm):
        if repaired_norm[repaired_pos] not in original_set:
            _check_added_sentence(
                repaired_sentences[repaired_pos], pending_sources, problems, original_text, replaced, own_outlets
            )
        repaired_pos += 1

    original_headings = {
        _norm(sentence)
        for sentence in original_sentences
        if _HEADING_LINE_RE.match(sentence) or _LIST_ITEM_LINE_RE.match(sentence)
    }
    for sentence in repaired_sentences:
        if _HEADING_LINE_RE.match(sentence) or _LIST_ITEM_LINE_RE.match(sentence):
            if _norm(sentence) not in original_headings:
                problems.append(f"repair added a heading or list item: {sentence[:120]!r}")

    for index in sorted(dependents):
        if original_norm[index] in repaired_norm:
            problems.append(
                "dependent sentence must be rewritten or deleted: "
                f"{original_sentences[index]!r}"
            )

    net_words = len(repaired.split()) - len(original.split())
    if net_words > REPAIR_MAX_NET_ADDED_WORDS:
        problems.append(
            f"repair grows the article by {net_words} words "
            f"(max {REPAIR_MAX_NET_ADDED_WORDS} more than it removes)"
        )
    return problems


__all__ = [
    "delete_flagged_sentences",
    "DEFAULT_PROMPT_PATH",
    "DEFAULT_REPAIR_PROMPT_PATH",
    "FACTS_SHEET_TOKEN",
    "ARTICLE_TOKEN",
    "REPAIR_MAX_NET_ADDED_WORDS",
    "REPAIR_MIN_NEW_SENTENCE_WORDS",
    "UNSUPPORTED_CLAUSES_TOKEN",
    "WriterInputError",
    "build_prompt",
    "build_repair_prompt",
    "load_template",
    "repair",
    "validate_repair",
    "write",
    "writer_view",
]

# --- editor pass (owner-approved 2026-12-04, docs/PLAN.md stage 7) ----------------------------------------
#
# After the writer and before the verifier, one more writer-role call copy-edits the draft: repeated facts,
# split names, awkward wording, speakers nobody introduced, unsupported commentary. The verifier then checks
# the edited text, so an edit cannot publish a claim the facts do not support. Code below refuses an edit
# that changed the front matter, added a number, a name or a quotation, kept too little or grew the article;
# a refused or failed edit leaves the writer's draft exactly as it was. The edit never fails a run.

DEFAULT_EDITOR_PROMPT_PATH = PROJECT_ROOT / "prompts" / "editor.md"

#: An edit keeps at least this share of the draft's body words: it removes repetition, not content.
EDIT_MIN_KEPT_SHARE = 0.7
#: Where the editor prompt lists the draft's copied sentences (nothing when there are none).
COPIED_TOKEN = "{{copied_sentences}}"
#: An edit may grow the body by at most this share: it tightens, never pads.
EDIT_MAX_GROWTH_SHARE = 0.05

_EDIT_NUMBER_RE = re.compile(r"\d+(?:[.,:]\d+)*")
_EDIT_QUOTE_RE = re.compile(r"[\"“]([^\"“”]{3,})[\"”]")
_EDIT_WORD_RE = re.compile(r"[A-Za-z][\w'’&-]*")


def _copied_note(copied: list[str] | None) -> str:
    """The editor's extra task when the draft copies its sources, or "" when it does not."""
    sentences = [_norm(sentence) for sentence in copied or [] if str(sentence).strip()]
    if not sentences:
        return ""
    return (
        "\n7. **Copied wording.** The sentences below repeat a source's wording, and the article is rejected "
        "if they stay as they are. Rebuild each one with a new structure and your own words, so no run of "
        "eight words survives. Keep its exact meaning: every figure, date, name, speaker and hedge stays, "
        "nothing gets stronger or weaker, and a quotation inside it stays word for word.\n"
        + "\n".join(f"   - {sentence}" for sentence in sentences)
    )


def build_edit_prompt(
    article: str,
    facts: Any,
    *,
    copied: list[str] | None = None,
    template: str | None = None,
    template_path: str | Path = DEFAULT_EDITOR_PROMPT_PATH,
) -> str:
    """The editor prompt: the draft and the numbered facts the writer used, never source prose.

    ``copied`` lists the draft's own sentences that repeat source wording, for the editor to reword.
    """
    _reject_source_prose(facts, "facts")
    if template is None:
        template = load_template(template_path)
    for token in (ARTICLE_TOKEN, FACTS_SHEET_TOKEN, COPIED_TOKEN):
        if token not in template:
            raise ValueError(f"editor prompt template has no {token} placeholder: {template_path}")
    sheet = _numbered_facts(writer_view(facts))
    # Substitute the article last so its own text is never rescanned for tokens.
    return (
        template.replace(COPIED_TOKEN, _copied_note(copied))
        .replace(FACTS_SHEET_TOKEN, sheet)
        .replace(ARTICLE_TOKEN, str(article or ""))
    )


def edit(
    article: str,
    facts: Any,
    *,
    run_state: RunState,
    copied: list[str] | None = None,
    prompt: str | None = None,
    generate: Callable[..., Generation] = default_generate,
    prompt_path: str | Path = DEFAULT_EDITOR_PROMPT_PATH,
    **kwargs: Any,
) -> Generation:
    """Ask the writer role once to copy-edit ``article``; check the result with :func:`validate_edit`."""
    if prompt is None:
        prompt = build_edit_prompt(article, facts, copied=copied, template_path=prompt_path)
    return generate("writer", prompt, run_state=run_state, **kwargs)


def _front_matter_block(text: str) -> str:
    body = _body_of_article(text)
    return _norm(text[: len(text) - len(body)])


def _edit_words(text: str) -> list[str]:
    return _EDIT_WORD_RE.findall(text)


def _proper_names(text: str) -> set[str]:
    """Folded capitalized words that do not open a sentence or a heading: the names a text uses."""
    names: set[str] = set()
    for line in text.splitlines():
        line = _HEADING_LINE_RE.sub("", _LIST_ITEM_LINE_RE.sub("", line))
        for sentence in _sentences(line):
            for word in _edit_words(sentence)[1:]:
                if word[0].isupper():
                    names.add(_fold(word))
    return names


def validate_edit(original: str, edited: str, facts: Any = None) -> list[str]:
    """Every reason to refuse an editor's output; an empty list means the edit may be verified.

    The edit must keep the front matter exactly, start its body the same way (no fence, no ``#``), add no
    number, no name the draft does not use and no quotation the draft does not hold word for word, keep at
    least :data:`EDIT_MIN_KEPT_SHARE` of the body's words, grow it by at most :data:`EDIT_MAX_GROWTH_SHARE`,
    and leak none of the facts sheet. ``facts`` is unused today; it is accepted so a later check can compare
    against the sheet without changing callers.
    """
    problems: list[str] = []
    original, edited = str(original or ""), str(edited or "")
    if not edited.strip():
        return ["edit is empty"]
    if _front_matter_block(original) != _front_matter_block(edited):
        problems.append("edit changed the front matter")
    before, after = _body_of_article(original), _body_of_article(edited)
    if after.lstrip().startswith(("```", "# ")):
        problems.append("edit body opens with a code fence or an H1")
    words_before, words_after = len(_edit_words(before)), len(_edit_words(after))
    if words_before and words_after < words_before * EDIT_MIN_KEPT_SHARE:
        problems.append(f"edit kept {words_after} of {words_before} words")
    if words_before and words_after > words_before * (1 + EDIT_MAX_GROWTH_SHARE):
        problems.append(f"edit grew the body from {words_before} to {words_after} words")
    new_numbers = sorted(set(_EDIT_NUMBER_RE.findall(after)) - set(_EDIT_NUMBER_RE.findall(before)))
    if new_numbers:
        problems.append(f"edit added numbers: {new_numbers}")
    folded_before = _fold(before)
    new_names = sorted(name for name in _proper_names(after) - _proper_names(before) if name not in folded_before)
    if new_names:
        problems.append(f"edit added names: {new_names}")
    for quote in _EDIT_QUOTE_RE.findall(after):
        if _fold(quote) not in folded_before:
            problems.append(f"edit changed or added a quotation: {quote[:80]!r}")
    problems.extend(f"edit leaked the facts sheet: {leak}" for leak in find_leaks(after))
    return problems
