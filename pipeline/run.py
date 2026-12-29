"""End-to-end pipeline orchestration.

One run does, in order: pause/cap checks, ingest (merged into
``data/pool.json``), cluster, score, gather, facts, write, verify, SEO, internal
links, cover, publish gates and publish. Eligible stories are tried in score
order (up to ``score.max_candidates_per_run``, gated by the model budget) and
the first one whose facts confirm is covered. At most one story is covered per
run, and unconfirmed candidates land in ``data/failed.json`` instead of being
immediately forgotten.

A single :class:`~providers.RunState` is created per run and threaded through
every stage that calls ``providers.generate`` (facts, writer, verifier, SEO), so
the writer's model family is recorded once and the verifier's fail-closed guard
can force a different family.

Safety (PLAN.md section 11):

* ``PAUSED=true`` or an open ``data/breaker.json`` stops the run (exit 0) until a
  human resets it.
* ``DAILY_CAP`` (environment, else ``safety.daily_cap``) stops the run once that
  many articles have been published today.
* The circuit breaker opens after ``safety.breaker_threshold`` consecutive
  faults (the pipeline misbehaving), or after ``safety.rejection_threshold``
  consecutive story rejections (a draft refused by the fact checker or the
  publish gates); ``data/reports/issue.md`` records the last failures. Skips
  and "nothing to cover" runs do not count.

Exit codes: ``0`` published / nothing-to-cover / paused, ``1`` configuration
error, ``2`` skipped (provider rate limit/outage, or no different-family
verifier available), ``3`` failed run (publish gate, verification, or write/SEO
failure). The breaker counts ``3`` only, resets both counts on a successful
publish, and is untouched by skips and "nothing to cover" runs.

``python -m pipeline.run`` runs the real pipeline; ``python -m pipeline.run
--dry-run [--dry-run-scenario pass|fail-verify|fail-gate]`` runs entirely on
sample data and mock providers inside a temp directory, never touching ``src/``
or the real ``data/`` state.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# Support `python -m pipeline.run` (namespace package): make sibling modules
# importable by their top-level names before any of them are imported.
_PIPELINE_DIR = Path(__file__).resolve().parent
if str(_PIPELINE_DIR) not in sys.path:
    sys.path.insert(0, str(_PIPELINE_DIR))

import cluster
import cover as cover_stage
import commons as commons_stage
import images as images_stage
import official as official_stage
import steam as steam_stage
import dryrun as dryrun_stage
import facts as facts_stage
import gates as gates_stage
import gaterepair as gaterepair_stage
import gather as gather_stage
import ingest as ingest_stage
import manual as manual_stage
import notify
import link as link_stage
import publish as publish_stage
import score as score_stage
import seo as seo_stage
import social as social_stage
import verify as verify_stage
import write as write_stage
from providers import (
    PROJECT_ROOT,
    Generation,
    MissingWriterFamilyError,
    ProviderError,
    RunState,
    SkipRun,
    generate as default_generate,
    load_config,
    load_env,
)

logger = logging.getLogger("gamersxpress.pipeline")

CIRCUIT_BREAKER_THRESHOLD = 3
DEFAULT_BREAKER_PATH = PROJECT_ROOT / "data" / "breaker.json"
DEFAULT_LAST_RUN_PATH = PROJECT_ROOT / "data" / "reports" / "last-run.json"

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_SKIP = 2
EXIT_FAIL = 3

_STATUS_EXIT = {
    "completed": EXIT_OK,
    "nothing": EXIT_OK,
    "paused": EXIT_OK,
    "skipped": EXIT_SKIP,
}

#: Default minimum usable claims (kinds confirmed/reported/estimate/statement) a
#: facts sheet needs before the writer may see it. Overridable through
#: ``readiness.min_claims`` in config.yaml.
DEFAULT_READINESS_MIN_CLAIMS = 6

#: Claim kinds the readiness check counts. A rumor or an opinion never makes a
#: sheet ready to write from, however many of them there are.
_READY_CLAIM_KINDS = frozenset({"confirmed", "reported", "estimate", "statement"})

#: Minimum extracted characters a gathered source needs before it counts toward
#: a candidate's post-gather source floor. Only a fallback now: gather.py stores
#: a prose measure (``prose_chars`` / ``body_status``) on every source it fetches,
#: and that is what is trusted. This length floor applies only to a source
#: written before the prose measure existed (or a dry-run fixture), so an old
#: gathered file is still counted the way it always was.
READINESS_MIN_SOURCE_CHARS = 400

#: Hard wall-clock ceiling for one run, from ``run.max_total_seconds``. When the
#: limit is reached between candidates the run stops starting new candidates and
#: finishes as ``skipped``; a candidate already in flight is never interrupted, so
#: this only bounds how many candidates a slow run attempts. ``0`` disables it.
DEFAULT_MAX_TOTAL_SECONDS = 900


def _tier_value(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _facts_readiness(
    payload: dict,
    *,
    min_sources: int,
    min_claims: int,
    min_distinct_owners: int = score_stage.DEFAULT_MIN_DISTINCT_OWNERS,
) -> tuple[bool, str | None]:
    """Whether a facts sheet is ready for the writer, and why not when it is not.

    Ready means at least ``min_sources`` distinct contributing sources (the sheet
    lists only sources that produced a claim; tier-3 pages never count), at least
    ``min_distinct_owners`` distinct owners among those sources (several outlets
    under one publisher count once), and at least ``min_claims`` claims whose kind
    is confirmed, reported, estimate or statement. A rumor or opinion never
    counts. Owners are counted with :func:`cluster.distinct_owners`, the same
    helper the score stage's eligibility gate uses, so this readiness check cannot
    disagree with it. Returns ``(ready, reason)`` where ``reason`` is
    ``"insufficient sources"``, ``"too few independent owners"`` or
    ``"too few facts"``.
    """
    sources = payload.get("sources") or []
    links = [
        str(source.get("link") or "")
        for source in sources
        if _tier_value(source.get("tier")) != 3
    ]
    contributing = len(cluster._normalized_urls(links))
    if contributing < int(min_sources):
        return False, "insufficient sources"
    if len(cluster.distinct_owners(sources)) < int(min_distinct_owners):
        return False, "too few independent owners"
    claims = payload.get("claims") or []
    usable = sum(1 for claim in claims if str(claim.get("kind") or "") in _READY_CLAIM_KINDS)
    if usable < int(min_claims):
        return False, "too few facts"
    return True, None


def _source_body_ok(source: dict) -> bool:
    """True when a gathered source carries article body (not just nav chrome).

    The prose measure stored by :func:`gather.gather` decides: a source is usable
    only when ``body_status`` is ``ok``. A ``headline_only`` source (page and
    feed both held no prose) may still contribute the claim its title states, but
    it is not a source *with body text* and never counts toward the source
    floor. A source with no ``body_status`` predates the measure (a dry-run
    fixture or an old sheet), so the legacy length test applies.
    """
    status = source.get("body_status")
    if status is not None:
        return status == "ok"
    return len(str(source.get("text") or "")) >= READINESS_MIN_SOURCE_CHARS


def _countable_gathered_sources(gathered: dict) -> list[dict]:
    """Gathered sources that can support a story and hold usable body text.

    A post-gather version of the score-stage source floor: a source counts only
    when it was fetched successfully, produced enough prose to extract claims
    from (``body_status`` ``ok``; see :func:`_source_body_ok`), did not disable
    fetching, and was not demoted to tier 3 (an external page on an unconfigured
    domain). This lets the run reject a candidate before spending any model call
    on it.
    """
    usable: list[dict] = []
    for source in gathered.get("sources") or []:
        if str(source.get("status") or "") != "ok":
            continue
        if not _source_body_ok(source):
            continue
        if source.get("fetchable") is False:
            continue
        if _tier_value(source.get("tier")) == 3:
            continue
        usable.append(source)
    return usable


def _readiness_source_count(gathered: dict) -> int:
    """How many gathered sources count toward the pre-facts source floor.

    Every :func:`_countable_gathered_sources` source counts. An official (tier-1)
    page that was fetched but held no readable body -- Xbox Wire builds its article
    with JavaScript, so only its title survives -- also counts, but only next to at
    least one source with body text: the facts still come from that text, while the
    official headline can confirm the story on its own (PLAN.md stage 6's tier-1
    rule). Without this, "official post + one outlet" stories never reach the facts
    stage even though they would confirm (owner decision, 2026-11-29).
    """
    with_body = _countable_gathered_sources(gathered)
    if not with_body:
        return 0
    body_links = {id(source) for source in with_body}
    official_titles = [
        source
        for source in gathered.get("sources") or []
        if id(source) not in body_links
        and str(source.get("status") or "") == "ok"
        and source.get("fetchable") is not False
        and _tier_value(source.get("tier")) == 1
    ]
    return len(with_body) + len(official_titles)


class _Timings:
    """Accumulate per-stage wall-clock durations for one run."""

    def __init__(self, clock: Callable[[], float] = time.perf_counter) -> None:
        self._clock = clock
        self.durations: dict[str, float] = {}

    @contextmanager
    def stage(self, name: str):
        start = self._clock()
        try:
            yield
        finally:
            self.durations[name] = round(
                self.durations.get(name, 0.0) + (self._clock() - start), 3
            )

    def as_dict(self) -> dict[str, float]:
        return dict(self.durations)


@dataclass
class Paths:
    """Every file and directory a run reads or writes (redirected for dry runs)."""

    pool: Path
    seen: Path
    failed: Path
    breaker: Path
    log: Path
    reports_dir: Path
    facts_dir: Path
    gathered_dir: Path
    articles_dir: Path
    covers_dir: Path
    images_dir: Path
    drafts_dir: Path
    entities: Path
    fonts_dir: Path
    page_template: Path
    checks_dir: Path
    performance: Path
    candidates_dir: Path
    feed_cache: Path
    feed_health: Path
    fetch_health: Path

    @property
    def last_run(self) -> Path:
        return self.reports_dir / "last-run.json"

    @property
    def issue(self) -> Path:
        return self.reports_dir / "issue.md"

    @property
    def social_dir(self) -> Path:
        """Social post drafts (docs/PLAN.md stage 13): ``data/social`` on a real run."""
        return self.reports_dir.parent / "social"


@dataclass
class RunResult:
    status: str
    run_state: RunState
    error: str | None = None
    report: dict = field(default_factory=dict)
    exit_code: int = EXIT_OK


def default_paths(dry_run: bool = False, dry_run_dir: str | Path | None = None) -> Paths:
    """Real project paths, or an isolated temp tree for a dry run."""
    if not dry_run:
        data = PROJECT_ROOT / "data"
        return Paths(
            pool=data / "pool.json",
            seen=data / "seen.json",
            failed=data / "failed.json",
            breaker=data / "breaker.json",
            log=data / "published-log.json",
            reports_dir=data / "reports",
            facts_dir=data / "facts",
            gathered_dir=data / "gathered",
            articles_dir=PROJECT_ROOT / "src" / "content" / "articles",
            covers_dir=PROJECT_ROOT / "public" / "covers",
            images_dir=PROJECT_ROOT / "public" / "images",
            drafts_dir=PROJECT_ROOT / "drafts",
            entities=data / "entities.json",
            fonts_dir=PROJECT_ROOT / "assets" / "fonts",
            page_template=PROJECT_ROOT / "src" / "pages" / "news" / "[id].astro",
            checks_dir=PROJECT_ROOT / "checks",
            performance=data / "topic-performance.json",
            candidates_dir=data / "candidates",
            feed_cache=data / "feed-cache.json",
            feed_health=data / "reports" / "feed-health.json",
            fetch_health=data / "reports" / "fetch-health.json",
        )

    base = Path(dry_run_dir) if dry_run_dir else Path(tempfile.mkdtemp(prefix="gx-dryrun-"))
    base.mkdir(parents=True, exist_ok=True)
    entities = base / "entities.json"
    if not entities.exists():
        source = PROJECT_ROOT / "data" / "entities.json"
        if source.is_file():
            shutil.copyfile(source, entities)
    return Paths(
        pool=base / "pool.json",
        seen=base / "seen.json",
        failed=base / "failed.json",
        breaker=base / "breaker.json",
        log=base / "published-log.json",
        reports_dir=base / "reports",
        facts_dir=base / "facts",
        gathered_dir=base / "gathered",
        articles_dir=base / "articles",
        covers_dir=base / "covers",
        images_dir=base / "images",
        drafts_dir=base / "drafts",
        entities=entities,
        fonts_dir=PROJECT_ROOT / "assets" / "fonts",
        page_template=PROJECT_ROOT / "src" / "pages" / "news" / "[id].astro",
        checks_dir=PROJECT_ROOT / "checks",
        performance=base / "topic-performance.json",
        candidates_dir=base / "candidates",
        feed_cache=base / "feed-cache.json",
        feed_health=base / "reports" / "feed-health.json",
        fetch_health=base / "reports" / "fetch-health.json",
    )


def _member_urls(chosen: dict | None) -> list[str]:
    """The links of the articles in the chosen cluster."""
    return [
        str(item.get("link"))
        for item in (chosen or {}).get("items") or []
        if isinstance(item, dict) and item.get("link")
    ]


# --- breaker -----------------------------------------------------------------


def load_breaker(path: str | Path = DEFAULT_BREAKER_PATH) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("consecutive_failures", 0)
    data.setdefault("consecutive_rejections", 0)
    data.setdefault("last_failure_date", None)
    data.setdefault("open", False)
    data.setdefault("recent_failures", [])
    return data


def save_breaker(breaker: dict, path: str | Path = DEFAULT_BREAKER_PATH) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(breaker, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


#: Failure kinds. A "fault" is the pipeline itself misbehaving (a crash, bad config, a verifier
#: that returns no usable verdict): it counts toward ``safety.breaker_threshold``. A "rejection" is
#: one story's draft refused by the fact checker or the publish gates, which is the checks doing
#: their job; it counts toward the much higher ``safety.rejection_threshold`` instead, a backstop
#: that still pauses publishing when every story fails for a reason no one has looked at.
FAULT = "fault"
REJECTION = "rejection"
REJECTION_THRESHOLD = 10


def record_failure(
    breaker: dict, message: str, *, now: dt.datetime, threshold: int,
    kind: str = FAULT, rejection_threshold: int = REJECTION_THRESHOLD,
) -> dict:
    if kind == REJECTION:
        breaker["consecutive_rejections"] = int(breaker.get("consecutive_rejections", 0)) + 1
        tripped = breaker["consecutive_rejections"] >= rejection_threshold
        message = f"rejected: {message}"
    else:
        breaker["consecutive_failures"] = int(breaker.get("consecutive_failures", 0)) + 1
        tripped = breaker["consecutive_failures"] >= threshold
    breaker["last_failure_date"] = now.date().isoformat()
    recent = list(breaker.get("recent_failures") or [])
    recent.append(message)
    breaker["recent_failures"] = recent[-3:]
    if tripped:
        if not breaker.get("open"):
            # The failing run's own alert announces the opening, so the paused-run reminder counts from here.
            breaker["last_paused_alert"] = now.isoformat()
        breaker["open"] = True
    return breaker


#: Hours between "still paused" Telegram reminders while the circuit breaker stays open.
PAUSED_REMINDER_HOURS = 24


def _paused_reminder_due(breaker: dict, now: dt.datetime) -> bool:
    """True when no reminder was sent yet, or the last one is at least a day old (or unreadable)."""
    last = breaker.get("last_paused_alert")
    if not last:
        return True
    try:
        sent = dt.datetime.fromisoformat(str(last))
    except ValueError:
        return True
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=dt.timezone.utc)
    return now - sent >= dt.timedelta(hours=PAUSED_REMINDER_HOURS)


def reset_breaker(breaker: dict) -> dict:
    breaker["consecutive_failures"] = 0
    breaker["consecutive_rejections"] = 0
    breaker["open"] = False
    breaker["recent_failures"] = []
    breaker.pop("last_paused_alert", None)
    return breaker


# --- helpers -----------------------------------------------------------------


def _env_flag(value: Any) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _load_yaml(path: str | Path | None) -> dict:
    import yaml

    target = Path(path) if path else _PIPELINE_DIR / "config.yaml"
    try:
        data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return {}
    return data if isinstance(data, dict) else {}


def _body_of(article: str) -> str:
    _front, body = gates_stage.parse_front_matter(article)
    return body


def _fold_clause(clause: object) -> str:
    """A flagged clause compared without case, trailing punctuation or extra spaces."""
    return " ".join(str(clause or "").split()).casefold().rstrip(" .!?")


def _no_image(**_kwargs: Any) -> None:
    """The image step of an offline run: there is no picture."""
    return None


def find_any_hero(
    *, title: str, entities: list[str], slug: str, public_dir: Path, category: str | None = None,
    videos: list[str] | None = None, outlets: list[str] | None = None,
) -> dict | None:
    """A picture for the story: Steam key art when it is about a PC game, else the thumbnail of the
    publisher's own trailer embedded in a source (official.py), else a Wikimedia Commons photo of the
    product (its category, then a search), else the publisher's own trailer found by a YouTube search,
    else GamersXpress's own picture for the article's category.
    Each photo step is strict and returns None when unsure."""
    hero = steam_stage.find_hero(title=title, entities=entities, slug=slug, public_dir=public_dir)
    if hero is None and videos:
        hero = official_stage.find_hero(
            title=title, entities=entities, slug=slug, public_dir=public_dir,
            videos=videos, outlets=outlets or [],
        )
    if hero is None:
        hero = commons_stage.find_hero(
            title=title, entities=entities, slug=slug, public_dir=public_dir, category=category,
        )
    if hero is None:
        # the sources embed no usable trailer: search YouTube for the publisher's own (skipped without a key)
        hero = official_stage.search_hero(
            title=title, entities=entities, slug=slug, public_dir=public_dir, outlets=outlets or [],
        )
    if hero is None:
        # no photo of the story: GamersXpress's own picture for its category, so every article has one
        hero = images_stage.default_hero(category=category, slug=slug, public_dir=public_dir)
    if hero is None:
        # A run looks in a temporary folder that holds no category pictures (only backfill copies them in), so
        # without this the fallback found nothing and the article went out with no picture. Ours are in the site.
        hero = images_stage.default_hero(category=category, slug=slug, public_dir=images_stage.PUBLIC_DIR)
        if hero is not None:
            # Put a copy where the other steps put theirs: the publish gate looks for <public_dir>/images/<slug>.webp
            staged = Path(public_dir) / "images" / f"{slug}.webp"
            try:
                staged.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(hero["path"], staged)
                hero = {**hero, "path": staged}
            except OSError:
                logger.exception("could not stage the category picture: the article goes without a picture")
                hero = None
    return hero


def _source_videos(gathered: dict | None) -> list[str]:
    """The YouTube ids the story's fetched source pages embed, in source order, without repeats."""
    videos: list[str] = []
    for source in (gathered or {}).get("sources") or []:
        if str(source.get("status") or "") != "ok":
            continue
        for video in source.get("videos") or []:
            if video not in videos:
                videos.append(video)
    return videos


def default_image_fn(dry_run: bool) -> Callable[..., dict | None]:
    """The picture lookup, except in a dry run, which never touches the network."""
    return _no_image if dry_run else find_any_hero


def _article_records(articles_dir: Path) -> list[dict]:
    records: list[dict] = []
    if not articles_dir.is_dir():
        return records
    for path in sorted(articles_dir.glob("*.md")):
        front, _body = gates_stage.parse_front_matter(path.read_text(encoding="utf-8"))
        records.append(
            {
                "id": path.stem,
                "title": str(front.get("title") or ""),
                "category": str(front.get("category") or ""),
                "pubDate": front.get("pubDate"),
                "entities": [str(e) for e in front.get("entities") or []],
                "sources": [
                    str(source.get("url"))
                    for source in front.get("sources") or []
                    if isinstance(source, dict) and source.get("url")
                ],
            }
        )
    return records


def _edit_draft(
    draft: str,
    facts: dict,
    writer: Generation,
    *,
    run_state: RunState,
    generate: Callable[..., Generation],
    edit_fn: Callable[..., Generation],
    source_texts: list[str] | None = None,
) -> tuple[str, dict]:
    """The editor pass (docs/PLAN.md stage 7): the edited draft when it passes, else ``draft`` unchanged.

    Returns ``(text, report)``. The edit is kept only when it came from the writer's own model family (so
    the verifier's independence is unchanged) and :func:`write.validate_edit` finds nothing wrong. Any
    provider error, a different family or a refused edit keeps the writer's draft and its family on
    ``run_state``; the editor never fails a run. When the draft copies ``source_texts`` over the publish
    gate's limit, the editor is told which sentences to reword, so the one repair is left for real errors.
    """
    copied = [item["clause"] for item in verify_stage.overlap_check(draft, source_texts)]
    if copied:
        logger.info("editor pass asked to reword %d copied sentence(s)", len(copied))
    try:
        extra = {"copied": copied} if copied else {}
        generation = edit_fn(draft, facts, run_state=run_state, generate=generate, **extra)
    except Exception as exc:  # noqa: BLE001 - an optional polish step must never end the run
        logger.warning("editor pass skipped (the draft is kept): %s", exc)
        run_state.generations["writer"] = writer
        return draft, {"applied": False, "reason": f"editor call failed: {exc}"}
    report = {"model": generation.model, "family": generation.family}
    if generation.family != writer.family:
        run_state.generations["writer"] = writer
        logger.warning(
            "editor pass refused (the draft is kept): family %s differs from the writer's %s",
            generation.family, writer.family,
        )
        return draft, {**report, "applied": False, "reason": "different model family"}
    edited = str(generation.value or "")
    problems = write_stage.validate_edit(draft, edited, facts)
    if problems:
        run_state.generations["writer"] = writer
        logger.warning("editor pass refused (the draft is kept): %s", "; ".join(problems))
        return draft, {**report, "applied": False, "reason": "; ".join(problems)}
    changed = write_stage._norm(edited) != write_stage._norm(draft)
    logger.info("editor pass %s", "applied" if changed else "made no change")
    return edited, {**report, "applied": True, "changed": changed,
                    "draft_chars": len(draft), "edited_chars": len(edited),
                    "copied_before": len(copied),
                    "copied_after": len(verify_stage.overlap_check(edited, source_texts))}


def _social_drafts(
    article_path: str | Path,
    *,
    slug: str,
    title: str,
    generate: Callable[..., Generation],
    social_dir: Path,
    now: dt.datetime,
) -> dict:
    """Stage 13: save the X and Reddit drafts for a published article. Never fails the run."""
    try:
        article = Path(article_path).read_text(encoding="utf-8")
        record = social_stage.make_drafts(
            article, slug=slug, title=title, url=notify.article_url(slug), generate=generate, now=now,
        )
        path = social_stage.save(record, social_dir)
    except Exception as exc:  # noqa: BLE001 - drafts for posting by hand must never end the run
        logger.warning("social drafts not made: %s", exc)
        return {"made": False, "reason": str(exc)[:500]}
    logger.info("social drafts saved: %s", path.name)
    return {"made": True, "model": record.get("model"), "family": record.get("family")}


# --- the run -----------------------------------------------------------------


def run(
    *,
    config_path: str | Path | None = None,
    paths: Paths | None = None,
    now: dt.datetime | None = None,
    env: dict | None = None,
    dry_run: bool = False,
    scenario: str = "pass",
    dry_run_dir: str | Path | None = None,
    generate: Callable[..., Generation] | None = None,
    ingest_fn: Callable[..., dict] | None = None,
    gather_fn: Callable[..., dict] | None = None,
    facts_fn: Callable[..., dict] | None = None,
    write_fn: Callable[..., Generation] | None = None,
    repair_fn: Callable[..., Generation] | None = None,
    edit_fn: Callable[..., Generation] | None = None,
    lengthen_fn: Callable[..., Generation] | None = None,
    verify_fn: Callable[..., Any] | None = None,
    seo_fn: Callable[..., dict] | None = None,
    link_fn: Callable[..., Any] | None = None,
    cover_fn: Callable[..., dict] | None = None,
    image_fn: Callable[..., dict | None] | None = None,
    gates_fn: Callable[..., Any] | None = None,
    manual: dict | None = None,
    performance: dict | None = None,
    link_checker: Callable[[str], Any] | None = None,
    site_checks: Callable[[str, str], tuple[bool, str]] | None = None,
) -> RunResult:
    """Run the whole pipeline once and return a :class:`RunResult`."""
    now = now or dt.datetime.now(dt.timezone.utc)
    env = env if env is not None else load_env()
    raw_config = _load_yaml(config_path)
    safety = raw_config.get("safety") or {}
    score_section = raw_config.get("score") or {}
    threshold = int(safety.get("breaker_threshold", CIRCUIT_BREAKER_THRESHOLD))
    rejection_threshold = int(safety.get("rejection_threshold", REJECTION_THRESHOLD))
    daily_cap = int(env.get("DAILY_CAP") or safety.get("daily_cap", 4))
    modes = tuple(safety.get("publish_modes") or publish_stage.PUBLISH_MODES)
    gate_repair = bool(safety.get("gate_repair", True))
    delete_unsupported = bool(safety.get("delete_unsupported", True))
    lengthen_short = bool(safety.get("lengthen_short_drafts", True))
    # The editor pass (owner-approved 2026-12-04, docs/PLAN.md stage 7): one copy-edit call after the writer.
    editor_enabled = bool((raw_config.get("editor") or {}).get("enabled", False))
    # Social post drafts (owner-approved 2026-12-20, docs/PLAN.md stage 13): one call after a publish.
    social_enabled = bool((raw_config.get("social") or {}).get("enabled", False))
    publish_mode = str(env.get("PUBLISH_MODE", "draft"))
    gates_config = gates_stage.load_gates_config(config_path)
    verify_config = verify_stage.load_verify_config(config_path)
    readiness_section = raw_config.get("readiness") or {}
    readiness_min_claims = int(
        readiness_section.get("min_claims", DEFAULT_READINESS_MIN_CLAIMS)
    )
    # min_sources is the shared content_limits value, read through the gates
    # config so the score gate, the readiness check and the publish gate agree.
    readiness_min_sources = int(gates_config.get("min_sources", score_stage.DEFAULT_MIN_SOURCES))
    # The owner floor is shared by the score-stage eligibility gate and the
    # post-gather readiness check (both call cluster.distinct_owners).
    min_distinct_owners = int(
        score_section.get(
            "min_distinct_owners", score_stage.DEFAULT_MIN_DISTINCT_OWNERS
        )
    )
    run_section = raw_config.get("run") or {}
    max_total_seconds = float(
        run_section.get("max_total_seconds", DEFAULT_MAX_TOTAL_SECONDS) or 0.0
    )
    run_started = time.monotonic()
    if manual is None:
        manual = manual_stage.parse_request(env)
    exclude_patterns = score_stage.load_exclude_title_patterns(raw_config)
    exclude_url_patterns = score_stage.load_exclude_url_patterns(raw_config)
    exclude_filters = {
        "url_patterns": exclude_url_patterns,
        "review_patterns": score_stage.load_exclude_review_title_patterns(raw_config),
        "review_url_patterns": score_stage.load_exclude_review_url_patterns(raw_config),
        "own_test_sources": score_stage.load_own_test_sources(raw_config),
    }
    try:
        sources = ingest_stage.load_sources(config_path)
    except ingest_stage.ConfigError:
        sources = []
    # Official sites with no feed: an outlet's link to one is fetched as an extra
    # source and credited to that site at tier 1 (docs/PLAN.md stage 5).
    attribution_sources = sources + (
        [] if dry_run else ingest_stage.load_official_sites(config_path)
    )
    official_domains = ingest_stage.official_domains(attribution_sources)
    max_official_links = int(
        (raw_config.get("gather") or {}).get(
            "max_official_links", gather_stage.DEFAULT_MAX_OFFICIAL_LINKS
        ) or 0
    )
    timings = _Timings()

    paths = paths or default_paths(dry_run, dry_run_dir)
    run_state = RunState()
    breaker = load_breaker(paths.breaker)
    stale_after = None
    if not dry_run:
        _windows, stale_after = ingest_stage.load_freshness(config_path)

    if generate is None:
        generate = dryrun_stage.make_generate(scenario) if dry_run else default_generate
    if dry_run and link_checker is None:
        link_checker = lambda url: 200  # offline dry runs never touch the network
    ingest_fn = ingest_fn or ingest_stage.run
    gather_fn = gather_fn or gather_stage.gather
    facts_fn = facts_fn or facts_stage.facts
    write_fn = write_fn or write_stage.write
    repair_fn = repair_fn or write_stage.repair
    lengthen_fn = lengthen_fn or write_stage.lengthen
    verify_fn = verify_fn or verify_stage.verify
    seo_fn = seo_fn or seo_stage.generate_seo
    base_link_fn = link_fn or link_stage.add_links

    def link_fn(article: str, index: dict, **kwargs: Any) -> Any:
        """Template headings ("What happened", "Context and comparison") are dropped before linking, so the gates and
        the published page see the story as one flowing text (gaterepair.drop_template_headings; owner, 2026-12-17)."""
        article, dropped = gaterepair_stage.drop_template_headings(article)
        if dropped:
            logger.info("dropped template headings: %s", ", ".join(dropped))
        return base_link_fn(article, index, **kwargs)

    cover_fn = cover_fn or cover_stage.generate_cover
    image_fn = image_fn or default_image_fn(dry_run)
    gates_fn = gates_fn or gates_stage.run_gates
    if performance is None:
        performance = score_stage.load_performance(paths.performance)

    edit_report: dict[str, Any] = {}

    def finish(status: str, error: str | None, *, exit_code: int | None = None, **extra: Any) -> RunResult:
        code = _STATUS_EXIT.get(status, EXIT_CONFIG) if exit_code is None else exit_code
        durations = timings.as_dict()
        report = {
            "status": status,
            "error": error,
            "exit_code": code,
            "generated_at": now.isoformat(),
            "breaker": dict(breaker),
            "breaker_threshold": threshold,
            "rejection_threshold": rejection_threshold,
            "manual_topic": manual["topic"] if manual else None,
            "timings": durations,
            "model_calls": run_state.calls,
            **run_state.report(),
            **({"editor": dict(edit_report)} if edit_report else {}),
            **extra,
        }
        publish_stage.write_last_run(report, paths.last_run)
        for stage_name, seconds in durations.items():
            logger.info("stage timing: %s %.3fs", stage_name, seconds)
        gather_stage.print_fetch_health_summary(gather_stage.load_fetch_health(paths.fetch_health))
        return RunResult(status, run_state, error, report, code)

    if publish_mode not in modes:
        logger.error("PUBLISH_MODE must be one of %s, got %r", modes, publish_mode)
        return finish("failed", f"PUBLISH_MODE must be one of {modes}, got {publish_mode!r}", exit_code=EXIT_CONFIG)

    if _env_flag(env.get("PAUSED")) or breaker.get("open"):
        logger.warning("run paused (PAUSED=%s, breaker.open=%s)", env.get("PAUSED"), breaker.get("open"))
        reminder = bool(breaker.get("open")) and _paused_reminder_due(breaker, now)
        if reminder:
            breaker["last_paused_alert"] = now.isoformat()
            save_breaker(breaker, paths.breaker)
        return finish("paused", "paused by PAUSED or an open circuit breaker", breaker_reminder=reminder)

    published_today = publish_stage.count_today(publish_stage.load_log(paths.log), now=now)
    if published_today >= daily_cap:
        logger.warning("daily cap reached (%d/%d)", published_today, daily_cap)
        return finish("paused", f"daily cap reached ({published_today}/{daily_cap})")

    # Tracks the in-flight article so a provider/transport error escaping a
    # stage can still save whatever draft exists (see the exception handlers).
    slug: str | None = None
    provisional_slug: str | None = None
    cluster_id: str | None = None
    chosen: dict | None = None
    draft: str | None = None

    try:
        if manual:
            # Owner-requested topic: no ingest, clustering or scoring. One cluster is
            # built from matching pooled items and the owner's URLs; every later stage
            # (gather, facts, readiness, write, verify, gates) still applies.
            with timings.stage("cluster"):
                pool = cluster.load_pool(paths.pool)
                failed = cluster.load_failed(paths.failed)
                clusters = manual_stage.build_clusters(
                    manual["topic"], manual["idea"], manual["urls"],
                    pool.get("items") or [], now=now,
                )
                for built in clusters:
                    ingest_stage.reattribute_items(built["items"], sources)
                    built["owners"] = sorted({i.get("owner") for i in built["items"] if i.get("owner")})
                    built["tiers"] = sorted({i.get("tier") for i in built["items"] if i.get("tier") is not None})
            logger.info("manual topic %r: %d source item(s)", manual["topic"], sum(len(c["items"]) for c in clusters))
        else:
            with timings.stage("ingest"):
                if dry_run:
                    items = dryrun_stage.sample_pool(now).get("items") or []
                else:
                    ingested = ingest_fn(
                        config_path,
                        output_dir=paths.candidates_dir,
                        cache_path=paths.feed_cache,
                        health_path=paths.feed_health,
                    )
                    items = ingested.get("items") or []
                # Drop promo/format headlines before they can cluster, so a deal
                # post can never join a story and inflate its source count.
                items = score_stage.filter_excluded_items(items, exclude_patterns, **exclude_filters)

            with timings.stage("cluster"):
                pool = cluster.load_pool(paths.pool)
                cluster.merge_items(pool, items, now=now, max_age=stale_after or cluster.DEFAULT_STALE_AFTER)
                # Credit each item to the source that owns its link before clustering
                # (a Wire item linking to IGN becomes IGN; unknown domains drop to
                # tier 3), then re-filter the merged pool so exclusion applies to
                # stale items carried over from earlier runs too.
                ingest_stage.reattribute_items(pool.get("items") or [], sources)
                pool["items"] = score_stage.filter_excluded_items(pool.get("items") or [], exclude_patterns, **exclude_filters)
                cluster.save_pool(pool, now=now, path=paths.pool)

                seen = cluster.load_seen(paths.seen)
                # Every article already on the site covers its sources, however it got there.
                covered = cluster.mark_articles_covered(seen, _article_records(paths.articles_dir), now=now)
                if covered:
                    logger.info("published articles added to the seen list: %s", ", ".join(covered))
                failed = cluster.load_failed(paths.failed)
                cluster_section = raw_config.get("cluster") or {}
                seen_cooldown = dt.timedelta(
                    days=float(cluster_section.get("seen_cooldown_days", cluster.SEEN_COOLDOWN.days))
                )
                failed_cooldown_hours = int(
                    cluster_section.get("failed_cooldown_hours", cluster.DEFAULT_FAILED_COOLDOWN_HOURS)
                )
                failed_max_attempts = int(
                    cluster_section.get("failed_max_attempts", cluster.DEFAULT_FAILED_MAX_ATTEMPTS) or 0
                )
                unconfirmed_max_attempts = int(
                    cluster_section.get(
                        "unconfirmed_max_attempts", cluster.DEFAULT_UNCONFIRMED_MAX_ATTEMPTS
                    ) or 0
                )
                min_event_overlap = int(
                    cluster_section.get("min_event_overlap", cluster.DEFAULT_EVENT_OVERLAP)
                )
                clusters = cluster.cluster_items(
                    pool.get("items"),
                    now=now,
                    seen=seen,
                    failed=failed,
                    cooldown=seen_cooldown,
                    failed_cooldown_hours=failed_cooldown_hours,
                    failed_max_attempts=failed_max_attempts,
                    unconfirmed_max_attempts=unconfirmed_max_attempts,
                    min_event_overlap=min_event_overlap,
                )
        if not clusters:
            return finish("nothing", "no new stories to cover")
        min_score = float(score_section.get("min_score", score_stage.DEFAULT_MIN_SCORE))
        min_score_corroborated = float(
            score_section.get("min_score_corroborated", score_stage.DEFAULT_MIN_SCORE_CORROBORATED)
        )
        max_candidates = int(
            score_section.get("max_candidates_per_run", score_stage.DEFAULT_MAX_CANDIDATES_PER_RUN)
        )
        max_candidates_per_entity = int(
            score_section.get(
                "max_candidates_per_entity",
                score_stage.DEFAULT_MAX_CANDIDATES_PER_ENTITY,
            )
        )
        budget = int(
            score_section.get("model_call_budget", score_stage.DEFAULT_MODEL_CALL_BUDGET)
        )
        max_sources_per_candidate = int(
            score_section.get(
                "max_sources_per_candidate", facts_stage.DEFAULT_MAX_SOURCES_PER_CANDIDATE
            )
        )
        weights = score_section.get("weights")
        # Build the candidate list with score.pick_candidates(): it ranks the
        # clusters once, then walks the ranked list, keeping the highest eligible
        # story that reaches its own threshold via score.min_score_for (a cluster
        # with two or more distinct owners clears min_score_corroborated while a
        # single-source story must reach min_score). It stops after
        # max_candidates_per_run stories (or when none are left).
        with timings.stage("score"):
            def _pick(pickable: list[dict], limit: int) -> list[dict]:
                return score_stage.pick_candidates(
                    pickable,
                    max_candidates=limit,
                    max_candidates_per_entity=max_candidates_per_entity,
                    min_score=min_score,
                    min_score_corroborated=min_score_corroborated,
                    weights=weights,
                    performance=performance,
                    min_sources=readiness_min_sources,
                    min_distinct_owners=min_distinct_owners,
                    blocked_topics=score_stage.load_blocked_topics(raw_config),
                    gaming_scene_keywords=score_stage.load_gaming_scene_keywords(raw_config),
                )

            if manual:
                candidates = list(clusters)
            else:
                # A story given one more try after the confirmation rules changed only
                # takes a slot fresh stories leave empty.
                candidates = _pick([c for c in clusters if not c.get("rules_retry")], max_candidates)
                retries = [c for c in clusters if c.get("rules_retry")]
                if retries and len(candidates) < max_candidates:
                    candidates += _pick(retries, max_candidates - len(candidates))
            # Single-source fallback (owner-requested 2026-12-04, docs/PLAN.md stage 4): a category with no
            # article for a while may also try stories from one trusted outlet, after the normal candidates.
            if not manual:
                fallback = score_stage.load_single_source_fallback(raw_config)
                open_categories = score_stage.fallback_categories(
                    fallback, _article_records(paths.articles_dir), now=now
                )
                if open_categories:
                    candidates += score_stage.pick_fallback_candidates(
                        clusters,
                        categories=open_categories,
                        max_candidates=fallback["max_candidates"],
                        min_score=fallback["min_score"],
                        exclude=[candidate.get("id") for candidate in candidates],
                        weights=weights,
                        performance=performance,
                        blocked_topics=score_stage.load_blocked_topics(raw_config),
                        gaming_scene_keywords=score_stage.load_gaming_scene_keywords(raw_config),
                    )
        if not candidates:
            return finish("nothing", "no story scored high enough")

        # Eligible stories are tried in score order and the first one whose
        # facts confirm is covered. Each attempt costs model calls (one per
        # source) so the search stops once the recorded budget is spent. An
        # unconfirmed candidate is recorded in data/failed.json keyed by its
        # member-URL hash: the same membership is not retried within the failed
        # cooldown, but when the story gains or loses a source it gets a fresh
        # chance. Candidates are written to a per-run report.
        candidates_report: list[dict] = []

        def _candidate_entry(cluster_dict: dict, **overrides: Any) -> dict:
            entry: dict[str, Any] = {
                "cluster_id": cluster_dict.get("id"),
                "title": cluster_dict.get("title"),
                "story_type": cluster_dict.get("story_type"),
                "category": cluster_dict.get("category"),
                "score": cluster_dict.get("score"),
                "tiers": cluster_dict.get("tiers"),
                "owners": cluster_dict.get("owners"),
                "source_count": len(cluster_dict.get("items") or []),
                "confirmed": None,
                "reason": None,
                "outcome": None,
                "model_calls": run_state.calls,
            }
            entry.update(overrides)
            return entry

        def _write_candidates_report(outcome: str) -> None:
            # Clusters that never became candidates because they are ineligible
            # (for example "too few sources") are listed too, so the report shows
            # why a story was skipped rather than silently dropping it.
            tried = {entry.get("cluster_id") for entry in candidates_report}
            patterns = score_stage.load_exclude_title_patterns(raw_config)
            blocked_topics = score_stage.load_blocked_topics(raw_config)
            gaming_scene_keywords = score_stage.load_gaming_scene_keywords(raw_config)
            skipped: list[dict] = []
            for cluster_dict in clusters:
                if cluster_dict.get("id") in tried:
                    continue
                reason = score_stage.ineligible_reason(
                    cluster_dict, patterns, readiness_min_sources, min_distinct_owners,
                    blocked_topics=blocked_topics,
                    gaming_scene_keywords=gaming_scene_keywords,
                )
                if reason is None:
                    continue
                skipped.append(
                    {
                        "cluster_id": cluster_dict.get("id"),
                        "title": cluster_dict.get("title"),
                        "source_count": score_stage.source_count(cluster_dict),
                        "reason": reason,
                    }
                )
            payload = {
                "generated_at": now.isoformat(),
                "outcome": outcome,
                "max_candidates_per_run": max_candidates,
                "model_call_budget": budget,
                "model_calls": run_state.calls,
                "timings": timings.as_dict(),
                "candidates": candidates_report,
                "skipped": skipped,
            }
            file_name = f"candidates-{now.strftime('%Y%m%dT%H%M%SZ')}.json"
            paths.reports_dir.mkdir(parents=True, exist_ok=True)
            (paths.reports_dir / file_name).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            logger.info(
                "candidate search: outcome=%s models_called=%d/%d candidates=%d",
                outcome, run_state.calls, budget, len(candidates_report),
            )
            for entry in candidates_report:
                tiers = ",".join(str(tier) for tier in entry.get("tiers") or []) or "-"
                owners = ",".join(str(owner) for owner in entry.get("owners") or []) or "-"
                logger.info(
                    "candidate: %r sources(tiers=%s owners=%s source_count=%s) "
                    "confirmed=%s reason=%s calls=%d",
                    entry.get("title"), tiers, owners, entry.get("source_count"),
                    entry.get("confirmed"), entry.get("reason"), entry.get("model_calls"),
                )

        chosen = None
        cluster_id = None
        gathered = None
        facts = None
        run_limit_reached = False
        for candidate in candidates:
            cluster_id = candidate["id"]
            # A single-source fallback story needs one source and one owner; the facts stage must then
            # confirm it with the trusted-outlet rule (checked below).
            single_source = bool(candidate.get("single_source_fallback"))
            story_min_sources = 1 if single_source else readiness_min_sources
            story_min_owners = 1 if single_source else min_distinct_owners
            # Hard wall-clock ceiling: checked between candidates only, so a
            # candidate already being gathered/fact-checked always runs to
            # completion. Hitting it stops the search and ends the run skipped.
            if max_total_seconds > 0 and time.monotonic() - run_started >= max_total_seconds:
                run_limit_reached = True
                candidates_report.append(
                    _candidate_entry(candidate, reason="run time limit", outcome="skipped")
                )
                logger.warning(
                    "run time limit reached (%.0fs); stopping candidate search",
                    max_total_seconds,
                )
                break
            if run_state.calls >= budget:
                candidates_report.append(
                    _candidate_entry(candidate, reason="model budget spent", outcome="skipped")
                )
                logger.info(
                    "model budget spent (%d/%d); stopping candidate search",
                    run_state.calls, budget,
                )
                break
            with timings.stage("gather"):
                if dry_run:
                    gathered = dryrun_stage.sample_gathered(cluster_id, now)
                else:
                    gathered = gather_fn(
                        candidate, output_dir=paths.gathered_dir, id=cluster_id,
                        **(
                            {
                                "official_domains": official_domains,
                                "max_official_links": max_official_links,
                            }
                            if gather_fn is gather_stage.gather and official_domains
                            else {}
                        ),
                    )
            # Credit each source to the domain its page finally resolved to and
            # record the fetch outcome per domain for the owner's health report.
            ingest_stage.reattribute_gathered(gathered, attribution_sources)
            gather_stage.update_fetch_health(gathered, paths.fetch_health, now=now)

            # Cheap readiness: reject a candidate whose gathered sources cannot
            # reach the source floor before spending any model call on it.
            countable = _readiness_source_count(gathered)
            if countable < story_min_sources:
                cluster.record_unconfirmed(failed, cluster_id, now=now)
                failed["unconfirmed"][str(cluster_id)]["reason"] = "insufficient sources"
                cluster.save_failed(failed, paths.failed)
                candidates_report.append(
                    _candidate_entry(
                        candidate, confirmed=False, reason="insufficient sources", outcome="not ready"
                    )
                )
                logger.warning(
                    "candidate %s not ready: insufficient sources (%d usable < %d)",
                    cluster_id, countable, story_min_sources,
                )
                gathered = None
                facts = None
                continue

            try:
                with timings.stage("facts"):
                    facts = facts_fn(
                        gathered, id=cluster_id, output_dir=paths.facts_dir,
                        generate=generate, run_state=run_state, now=now,
                        title=candidate.get("title"), entities=candidate.get("entities"),
                        max_sources=max_sources_per_candidate,
                        model_call_budget=budget,
                    )
            except facts_stage.UnconfirmedStory as exc:
                if getattr(exc, "budget_truncated", False):
                    # The run's model-call budget, not the story, cut extraction
                    # short: the verdict is an artifact of the budget. Report the
                    # candidate as incomplete but do NOT remember it as failed or
                    # touch the breaker, so the same cluster is eligible again on
                    # the next run. The budget is spent, so the search stops.
                    candidates_report.append(
                        _candidate_entry(
                            candidate, confirmed=False,
                            reason="model budget spent mid-extraction", outcome="incomplete",
                        )
                    )
                    logger.warning(
                        "candidate %s incomplete: model budget spent mid-extraction", cluster_id
                    )
                    gathered = None
                    facts = None
                    break
                cluster.record_unconfirmed(failed, cluster_id, now=now, verdict=True)
                cluster.save_failed(failed, paths.failed)
                candidates_report.append(
                    _candidate_entry(candidate, confirmed=False, reason="unconfirmed", outcome="dropped")
                )
                logger.warning("candidate %s not covered: unconfirmed", cluster_id)
                gathered = None
                facts = None
                continue
            # Confirmation is not enough to write: the sheet must also be ready
            # (enough contributing sources and enough usable claims). A not-ready
            # candidate is remembered like an unconfirmed one, counts toward no
            # breaker, and the search moves on to the next candidate.
            ready, not_ready = _facts_readiness(
                facts,
                min_sources=story_min_sources,
                min_claims=readiness_min_claims,
                min_distinct_owners=story_min_owners,
            )
            rule = str((facts.get("confirmation") or {}).get("rule") or "")
            if ready and single_source and rule != "trusted-outlet":
                # One outlet alone may carry a story only for its own first-hand work.
                ready, not_ready = False, f"single source not confirmed by its own work (rule {rule or 'none'})"
            if not ready:
                cluster.record_unconfirmed(failed, cluster_id, now=now)
                failed["unconfirmed"][str(cluster_id)]["reason"] = not_ready
                cluster.save_failed(failed, paths.failed)
                candidates_report.append(
                    _candidate_entry(
                        candidate, confirmed=True, reason=not_ready, outcome="not ready"
                    )
                )
                logger.warning("candidate %s not ready: %s", cluster_id, not_ready)
                gathered = None
                facts = None
                continue
            chosen = candidate
            candidates_report.append(
                _candidate_entry(
                    candidate, confirmed=True, outcome="selected",
                    **({"single_source_fallback": True} if single_source else {}),
                )
            )
            if single_source:
                gates_config = {**gates_config, "min_sources": 1}
            break

        _write_candidates_report(
            "story chosen" if chosen is not None else "no confirmed story"
        )
        if chosen is None:
            if not candidates_report:
                return finish("nothing", "model budget spent before any candidate could be tried")
            if run_limit_reached:
                return finish("skipped", "run time limit")
            return finish("nothing", "no eligible candidate confirmed itself")

        with timings.stage("write"):
            if manual and manual.get("idea"):
                suffix = manual_stage.angle_suffix(manual["idea"])
                primary_prompt = write_stage.build_prompt(facts)
                fallback_prompt = write_stage.build_fallback_prompt(facts, primary=primary_prompt)
                extra = {} if fallback_prompt == primary_prompt else {"fallback_prompt": fallback_prompt + suffix}
                writer = write_fn(
                    facts, run_state=run_state, generate=generate,
                    prompt=primary_prompt + suffix, **extra,
                )
            else:
                writer = write_fn(facts, run_state=run_state, generate=generate)

        # The writer produced an article, so a later verify or gate failure counts
        # as an attempt against this story; skips and provider outages never reach
        # this point and so are not counted.
        def _record_attempt(reason: str) -> None:
            cluster.record_attempt(
                failed, cluster_id,
                primary_entities=chosen.get("entities"),
                story_type=chosen.get("story_type"),
                reason=reason, now=now,
                member_urls=_member_urls(chosen),
            )
            cluster.save_failed(failed, paths.failed)

        provisional_slug = seo_stage.slugify(chosen.get("title") or cluster_id)
        draft = writer.value
        # A dry run's mock writer only echoes its prompt, so an edit there could never pass; skip the call.
        if editor_enabled and not dry_run:
            with timings.stage("edit"):
                draft, outcome = _edit_draft(
                    draft, facts, writer, run_state=run_state, generate=generate,
                    edit_fn=edit_fn or write_stage.edit,
                    source_texts=gates_stage.gathered_texts(gathered),
                )
            edit_report.update(outcome)
        with timings.stage("verify"):
            verify_report = verify_fn(
                draft, facts, run_state=run_state, generate=generate,
                report_dir=paths.reports_dir, id=cluster_id,
                source_texts=gates_stage.gathered_texts(gathered),
            )

        # One repair attempt: an article_rejected verdict with unsupported
        # clauses gets a single writer call to delete or re-ground them, then a
        # full re-verification. A verifier_output_invalid verdict (no usable
        # verdict) is never repaired, and no article is ever repaired twice.
        # Timed as its own "repair" stage so verifier latency stays visible.
        # The repair is also validated against the draft it came from: one that
        # changed an unflagged sentence, left a fragment or echoed the prompt's
        # facts sheet is rejected below without a second verification call, with
        # the original draft kept and the same failure as a failed re-verify.
        repair_problems: list[str] = []
        # The sentence that states the story's news is never deleted in code (2026-12-22).
        central_values = write_stage.central_claim_values(facts)
        if verify_report.failure_reason == "article_rejected" and verify_report.unsupported:
            changed_clauses = list(verify_report.unsupported)
            sentence_reasons = {
                str(sentence.get("clause") or ""): str(sentence.get("difference") or "").strip()
                for sentence in verify_report.model_sentences or []
                if isinstance(sentence, dict)
            }
            # Code checks record their own reason ("only says which outlets
            # covered the story", "not in Polygon's report"); it wins.
            for detail in verify_report.unsupported_detail or []:
                if isinstance(detail, dict) and str(detail.get("reason") or "").strip():
                    sentence_reasons[str(detail.get("clause") or "")] = str(detail["reason"]).strip()
            flagged_clauses = [
                {
                    "clause": clause,
                    "reason": sentence_reasons.get(clause) or "flagged as unsupported by the facts",
                }
                for clause in changed_clauses
            ]
            # A sentence the checker flagged as a rumor the story does not need is deleted in code, before
            # any writer call: the writer only ever re-worded such sentences, and a re-wording of a rumor is
            # still a rumor. When that clears every flagged clause the writer is not called at all.
            rumor_clauses = [
                str(item.get("clause") or "")
                for item in verify_report.unsupported_detail or []
                if isinstance(item, dict) and item.get("category") == "rumors_stated_as_fact"
            ]
            working, deleted = (draft, [])
            if rumor_clauses:
                working, deleted = write_stage.delete_flagged_sentences(
                    draft, rumor_clauses, central_values=central_values
                )
            if deleted:
                logger.info("repair deleted %d rumor sentence(s) in code: %s", len(deleted), deleted)
                gone = {_fold_clause(clause) for clause in rumor_clauses}
                flagged_clauses = [item for item in flagged_clauses if _fold_clause(item["clause"]) not in gone]
            with timings.stage("repair"):
                if flagged_clauses:
                    repaired_text = repair_fn(
                        working, flagged_clauses, facts, run_state=run_state, generate=generate,
                    ).value
                else:
                    repaired_text = working
                publish_stage.save_repair(
                    draft, repaired_text, slug=provisional_slug, drafts_dir=paths.drafts_dir,
                    changed_clauses=changed_clauses,
                )
                repair_problems = (
                    write_stage.validate_repair(working, repaired_text, [item["clause"] for item in flagged_clauses])
                    if flagged_clauses
                    else []
                )
            if repair_problems:
                logger.warning(
                    "repair rejected (the original draft is kept): %s",
                    "; ".join(repair_problems),
                )
            else:
                draft = repaired_text
                with timings.stage("verify"):
                    verify_report = verify_fn(
                        draft, facts, run_state=run_state, generate=generate,
                        report_dir=paths.reports_dir, id=cluster_id,
                        source_texts=gates_stage.gathered_texts(gathered),
                        repair={
                            "attempted": True,
                            "changed_clauses": changed_clauses,
                            "deleted_sentences": deleted,
                            "original_chars": len(writer.value),
                            "repaired_chars": len(repaired_text),
                        },
                    )

        # Last resort, in code: when the rewrite still leaves unsupported sentences
        # (or was itself rejected), delete exactly those sentences and verify once
        # more. A deletion cannot add a claim, so the article can only get more
        # accurate; delete_flagged_sentences keeps the lead, takes a dependent
        # "This ..." sentence and an emptied heading with it, and refuses when more
        # than a third of the body would go. Numbers the code check could not match
        # are not sentences the verifier flagged, so that failure is left as it is.
        if (
            delete_unsupported
            and not verify_report.passed
            and verify_report.failure_reason == "article_rejected"
            and verify_report.unsupported
            and not verify_report.unmatched_numbers
        ):
            trimmed, removed = write_stage.delete_flagged_sentences(
                draft, list(verify_report.unsupported), central_values=central_values
            )
            if not removed and any(
                write_stage.states_central_claim(clause, central_values)
                for clause in verify_report.unsupported
            ):
                logger.warning(
                    "verify rejected the sentence that states the headline fact; it is not deleted "
                    "(an article without its news is no article): %s",
                    [c for c in verify_report.unsupported if write_stage.states_central_claim(c, central_values)],
                )
            # A deletion that leaves the body under the publish gate's word floor goes ahead
            # when the lengthen pass is on: the trimmed draft is verified, and the floor is
            # then the gates' only complaint, so the lengthen pass can add unused facts back
            # (owner, 2026-12-19). With it off such a deletion can only fail at the gates,
            # so skip it (and its extra verifier call) and fail here, naming the real cause.
            min_words = int(gates_config["min_words"])  # the floor the gates will apply (this run's config)
            trimmed_words = gates_stage._count_words(write_stage._body_of_article(trimmed)) if removed else 0
            if removed and trimmed_words < min_words and lengthen_short:
                logger.info(
                    "deleting %d sentence(s) leaves %d words (min %d); the lengthen pass may add unused facts",
                    len(removed), trimmed_words, min_words,
                )
            elif removed and trimmed_words < min_words:
                logger.info(
                    "verify still rejected %d clause(s); deleting %d sentence(s) would leave %d words "
                    "(min %d), so the draft is not trimmed",
                    len(verify_report.unsupported), len(removed), trimmed_words, min_words,
                )
                repair_problems = [
                    *repair_problems,
                    f"deleting the flagged sentences would leave {trimmed_words} words (min {min_words})",
                ]
                removed = []
            if removed:
                logger.info(
                    "verify still rejected %d clause(s); deleted %d sentence(s) in code and verifying again: %s",
                    len(verify_report.unsupported), len(removed), removed,
                )
                publish_stage.save_repair(
                    draft, trimmed, slug=provisional_slug, drafts_dir=paths.drafts_dir,
                    changed_clauses=list(verify_report.unsupported),
                )
                with timings.stage("verify"):
                    trimmed_report = verify_fn(
                        trimmed, facts, run_state=run_state, generate=generate,
                        report_dir=paths.reports_dir, id=cluster_id,
                        source_texts=gates_stage.gathered_texts(gathered),
                        repair={
                            "attempted": True,
                            "changed_clauses": list(verify_report.unsupported),
                            "deleted_sentences": removed,
                            "original_chars": len(draft),
                            "repaired_chars": len(trimmed),
                        },
                    )
                if trimmed_report.passed:
                    draft, verify_report, repair_problems = trimmed, trimmed_report, []
                else:
                    verify_report = trimmed_report

        if not verify_report.passed:
            reason = verify_report.failure_reason or "unknown"
            _record_attempt(reason)
            failures = list(verify_report.unsupported)
            if verify_report.unmatched_detail:
                failures.extend(
                    verify_stage.describe_unmatched(item) for item in verify_report.unmatched_detail
                )
            else:
                failures.extend(verify_report.unmatched_numbers)
            failures.extend(f"repair rejected: {problem}" for problem in repair_problems)
            return _fail(
                self_finish=finish, breaker=breaker, paths=paths, threshold=threshold, now=now,
                status="failed", exit_code=EXIT_FAIL,
                error=f"verification failed ({reason})",
                kind=REJECTION if reason == "article_rejected" else FAULT,
                rejection_threshold=rejection_threshold,
                slug=provisional_slug, cluster_id=cluster_id, chosen=chosen,
                article=draft, cover_path=None,
                failures=failures or ["verify failed"],
            )

        with timings.stage("seo"):
            seo = seo_fn(
                draft, facts, run_state=run_state, generate=generate,
                entities_path=paths.entities, articles_dir=paths.articles_dir,
                drafts_dir=paths.drafts_dir, config=verify_config,
            )
        slug = seo["slug"]

        cover_staging = Path(tempfile.mkdtemp(prefix="gx-cover-"))
        try:
            with timings.stage("publish"):
                cover = cover_fn(
                    slug, seo["title"], seo["category"],
                    output_dir=cover_staging, fonts_dir=paths.fonts_dir,
                )

                index = link_stage.build_index(_article_records(paths.articles_dir))
                linked = link_fn(draft, index, self_id=slug, now=now)
                body = _body_of(linked.article)
                # A real picture for the story, when a safe source has one. It must never
                # stop an article from publishing: any problem means no picture.
                hero = None
                try:
                    with timings.stage("image"):
                        hero = image_fn(
                            title=seo["title"], entities=list(seo.get("entities") or []), slug=slug,
                            public_dir=cover_staging / "public", category=seo.get("category"),
                            videos=_source_videos(gathered),
                            outlets=[str(source.get("name") or "") for source in sources],
                        )
                except Exception:
                    logger.exception("image lookup failed: the article goes without a picture")
                front = publish_stage.build_front_matter(
                    facts, seo, cover, hero=(hero or {}).get("hero"), pub_date=publish_stage.publish_time(now),
                )
                article = publish_stage.assemble_article(body, front)

            def run_gates(text: str, report: Any) -> Any:
                return gates_fn(
                    text, slug=slug, facts=facts, cluster_id=cluster_id, gathered=gathered,
                    verify_report=report.to_dict(), run_state=run_state, config=gates_config,
                    articles_dir=paths.articles_dir, page_template=paths.page_template,
                    public_dir=cover_staging / "public", now=now,
                    link_checker=link_checker, site_checks=site_checks,
                )

            with timings.stage("gates"):
                gate_result = run_gates(article, verify_report)

            # One rescue for a gate failure. When every failure traces to specific
            # sentences (a restated sentence, a date said a third time, copied
            # wording, a banned phrase), a single repair deletes or rewrites just
            # those, the draft is verified again, and the gates run again. A failure
            # no sentence is behind (a thin section, a missing source) is not
            # repairable and rejects the draft as before.
            # Thin sections first: fold each into a neighbour (no model call, nothing lost).
            if (
                not gate_result.passed and gate_repair
                and any(str(failure).startswith("thin section:") for failure in gate_result.failures)
            ):
                folded_draft, folded_headings = gaterepair_stage.fold_draft(draft)
                if folded_headings:
                    folded_linked = link_fn(folded_draft, index, self_id=slug, now=now)
                    folded_article = publish_stage.assemble_article(_body_of(folded_linked.article), front)
                    with timings.stage("gates"):
                        folded_result = run_gates(folded_article, verify_report)
                    logger.info(
                        "thin sections folded into their neighbours (%s): gates %s",
                        "; ".join(folded_headings), "passed" if folded_result.passed else "still fail",
                    )
                    draft, article, gate_result = folded_draft, folded_article, folded_result

            if not gate_result.passed and gate_repair:
                _draft_front, draft_body = gates_stage.parse_front_matter(draft)
                requests, unfixable = gaterepair_stage.repair_requests(
                    gate_result.failures, draft_body,
                    source_texts=gates_stage.gathered_texts(gathered),
                    name_text=" ".join(
                        [str(front.get("title") or ""), *[str(e) for e in front.get("entities") or []]]
                    ),
                    settings=gates_config,
                )
                if unfixable or not requests:
                    logger.info("gate failures are not repairable: %s", "; ".join(unfixable or gate_result.failures))
                else:
                    gate_clauses = [request["clause"] for request in requests]
                    with timings.stage("repair"):
                        fixed = repair_fn(
                            draft, requests, facts, run_state=run_state, generate=generate,
                        )
                        publish_stage.save_repair(
                            draft, fixed.value, slug=slug, drafts_dir=paths.drafts_dir,
                            changed_clauses=gate_clauses,
                        )
                        gate_repair_problems = write_stage.validate_repair(draft, fixed.value, gate_clauses)
                    if gate_repair_problems:
                        logger.warning(
                            "gate repair rejected (the draft is kept): %s", "; ".join(gate_repair_problems)
                        )
                    else:
                        with timings.stage("verify"):
                            recheck = verify_fn(
                                fixed.value, facts, run_state=run_state, generate=generate,
                                report_dir=paths.reports_dir, id=cluster_id,
                                source_texts=gates_stage.gathered_texts(gathered),
                                repair={
                                    "attempted": True,
                                    "stage": "gates",
                                    "changed_clauses": gate_clauses,
                                    "original_chars": len(draft),
                                    "repaired_chars": len(fixed.value),
                                },
                            )
                        if not recheck.passed:
                            logger.warning(
                                "gate repair failed re-verification (%s): the draft is kept",
                                recheck.failure_reason,
                            )
                        else:
                            fixed_linked = link_fn(fixed.value, index, self_id=slug, now=now)
                            fixed_article = publish_stage.assemble_article(_body_of(fixed_linked.article), front)
                            with timings.stage("gates"):
                                fixed_result = run_gates(fixed_article, recheck)
                            logger.info(
                                "gate repair: %d sentence(s) changed, gates %s",
                                len(gate_clauses), "passed" if fixed_result.passed else "still fail",
                            )
                            draft, verify_report = fixed.value, recheck
                            article, gate_result = fixed_article, fixed_result

            # Last rescue: a verified draft whose only failure is the word floor gets one
            # writer call that may add facts it left out (and change nothing else), then
            # a full re-verification and the gates again.
            short_by = _only_short_of_words(gate_result.failures) if not gate_result.passed else None
            if short_by and lengthen_short:
                words_now, min_words = short_by
                with timings.stage("lengthen"):
                    longer = lengthen_fn(
                        draft, facts, words=words_now, min_words=min_words,
                        run_state=run_state, generate=generate,
                    )
                    publish_stage.save_repair(
                        draft, longer.value, slug=slug, drafts_dir=paths.drafts_dir, changed_clauses=[],
                    )
                    lengthen_problems = write_stage.validate_lengthen(draft, longer.value, min_words=min_words)
                if lengthen_problems:
                    logger.warning("lengthen rejected (the draft is kept): %s", "; ".join(lengthen_problems))
                else:
                    with timings.stage("verify"):
                        recheck = verify_fn(
                            longer.value, facts, run_state=run_state, generate=generate,
                            report_dir=paths.reports_dir, id=cluster_id,
                            source_texts=gates_stage.gathered_texts(gathered),
                            repair={
                                "attempted": True,
                                "stage": "lengthen",
                                "changed_clauses": [],
                                "original_chars": len(draft),
                                "repaired_chars": len(longer.value),
                            },
                        )
                    if not recheck.passed:
                        logger.warning(
                            "lengthened draft failed re-verification (%s): the draft is kept",
                            recheck.failure_reason,
                        )
                    else:
                        longer_linked = link_fn(longer.value, index, self_id=slug, now=now)
                        longer_article = publish_stage.assemble_article(_body_of(longer_linked.article), front)
                        with timings.stage("gates"):
                            longer_result = run_gates(longer_article, recheck)
                        logger.info(
                            "lengthen: %d -> %d words, gates %s",
                            words_now, write_stage.body_words(longer.value),
                            "passed" if longer_result.passed else "still fail",
                        )
                        draft, verify_report = longer.value, recheck
                        article, gate_result = longer_article, longer_result

            if not gate_result.passed:
                _record_attempt("gate failure")
                return _fail(
                    self_finish=finish, breaker=breaker, paths=paths, threshold=threshold, now=now,
                    status="failed", exit_code=EXIT_FAIL, error="publish gates failed",
                    kind=REJECTION, rejection_threshold=rejection_threshold,
                    slug=slug, cluster_id=cluster_id, chosen=chosen,
                    article=article, cover_path=cover.get("path"), failures=gate_result.failures,
                    gates=gate_result.to_dict(),
                )

            with timings.stage("publish"):
                result = publish_stage.publish(
                    article, slug=slug, title=seo["title"], category=seo["category"], mode=publish_mode,
                    cover_path=cover.get("path"), cluster_id=cluster_id, cluster=chosen,
                    articles_dir=paths.articles_dir, covers_dir=paths.covers_dir,
                    log_path=paths.log, seen_path=paths.seen, now=now,
                    verification=publish_stage.verification_label(facts),
                    hero_path=(hero or {}).get("path"), images_dir=paths.images_dir,
                )
        finally:
            shutil.rmtree(cover_staging, ignore_errors=True)

        cluster.clear_attempt(
            failed, primary_entities=chosen.get("entities"), story_type=chosen.get("story_type"),
            member_urls=_member_urls(chosen),
        )
        cluster.clear_unconfirmed(failed, cluster_id)
        cluster.save_failed(failed, paths.failed)
        reset_breaker(breaker)
        save_breaker(breaker, paths.breaker)
        social_report: dict[str, Any] = {}
        if social_enabled:
            with timings.stage("social"):
                social_report = _social_drafts(
                    result["article_path"], slug=slug, title=seo["title"], generate=generate,
                    social_dir=paths.social_dir, now=now,
                )
        logger.info("run completed: slug=%s mode=%s", slug, result["mode"])
        return finish(
            "completed", None, slug=slug, cluster_id=cluster_id, category=seo["category"],
            mode=result["mode"], article_path=result["article_path"], score=chosen.get("score"),
            gates=gate_result.to_dict(), verification=result["verification"],
            **({"social": social_report} if social_report else {}),
        )

    except SkipRun as exc:
        logger.warning("run skipped: %s", exc)
        return _skip(
            self_finish=finish, breaker=breaker, paths=paths, error=str(exc),
            slug=slug or provisional_slug, cluster_id=cluster_id, chosen=chosen,
            article=draft,
            # "verifier": verification never completed, which the alert reports as a
            # technical failure, not as a story the verifier rejected.
            skip_role=getattr(exc, "role", None),
            story_title=(chosen or {}).get("title"),
        )
    except (ProviderError, OSError, http.client.HTTPException) as exc:
        # A provider or transport failure is an outage, not a bad article: skip
        # (exit 2), leave the breaker alone, and keep any draft already written.
        logger.warning("run skipped due to provider/transport error: %s", exc)
        return _skip(
            self_finish=finish, breaker=breaker, paths=paths,
            error=f"{type(exc).__name__}: {exc}",
            slug=slug or provisional_slug, cluster_id=cluster_id, chosen=chosen,
            article=draft,
        )
    except (facts_stage.UnconfirmedStory, facts_stage.FactsError) as exc:
        if candidates_report:
            _write_candidates_report("facts error")
        save_breaker(breaker, paths.breaker)
        logger.warning("story dropped: %s", exc)
        return finish("nothing", str(exc))
    except MissingWriterFamilyError as exc:
        return _fail(
            self_finish=finish, breaker=breaker, paths=paths, threshold=threshold, now=now,
            status="failed", exit_code=EXIT_FAIL, error=str(exc),
        )
    except (seo_stage.SeoError, write_stage.WriterInputError) as exc:
        return _fail(
            self_finish=finish, breaker=breaker, paths=paths, threshold=threshold, now=now,
            status="failed", exit_code=EXIT_FAIL, error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001 - record and fail closed
        logger.exception("unexpected pipeline failure")
        return _fail(
            self_finish=finish, breaker=breaker, paths=paths, threshold=threshold, now=now,
            status="failed", exit_code=EXIT_FAIL, error=f"{type(exc).__name__}: {exc}",
        )


def _skip(
    *,
    self_finish: Callable[..., RunResult],
    breaker: dict,
    paths: Paths,
    error: str,
    slug: str | None = None,
    cluster_id: str | None = None,
    chosen: dict | None = None,
    article: str | None = None,
    cover_path: str | Path | None = None,
    failures: list[str] | None = None,
    **extra: Any,
) -> RunResult:
    """End the run as skipped (exit 2) without touching the circuit breaker.

    Used when a provider/transport error escapes a stage: no article was judged
    bad, so nothing is counted against the story. A draft, when one exists, is
    still written so the work is not lost.
    """
    if article is not None and slug:
        publish_stage.save_draft(
            article, slug=slug, cover_path=cover_path, drafts_dir=paths.drafts_dir,
            failures=failures,
        )
    save_breaker(breaker, paths.breaker)
    return self_finish(
        "skipped", error, exit_code=EXIT_SKIP,
        slug=slug, cluster_id=cluster_id, category=(chosen or {}).get("category"),
        failures=failures or [], **extra,
    )


_SHORT_BODY_RE = re.compile(r"body has (\d+) words \(min (\d+)\)")


def _only_short_of_words(failures: list[Any]) -> tuple[int, int] | None:
    """``(words, min_words)`` when the word floor is the gates' only complaint, else None.

    The site's own check-articles run repeats the same finding in its table; it counts as
    the same failure only when every article it fails ("\u2717" lines) fails for words alone.
    """
    found: tuple[int, int] | None = None
    for failure in failures or []:
        text = str(failure)
        if text.startswith("check-articles failed"):
            reasons = [line.split(": ", 1)[-1] for line in text.splitlines() if line.lstrip().startswith("\u2717")]
            if not reasons or not all(_SHORT_BODY_RE.fullmatch(reason.strip()) for reason in reasons):
                return None
            continue
        match = _SHORT_BODY_RE.fullmatch(text.strip())
        if not match:
            return None
        found = (int(match.group(1)), int(match.group(2)))
    return found


def _fail(
    *,
    self_finish: Callable[..., RunResult],
    breaker: dict,
    paths: Paths,
    threshold: int,
    now: dt.datetime,
    status: str,
    exit_code: int,
    error: str,
    slug: str | None = None,
    cluster_id: str | None = None,
    chosen: dict | None = None,
    article: str | None = None,
    cover_path: str | Path | None = None,
    failures: list[str] | None = None,
    kind: str = FAULT,
    rejection_threshold: int = REJECTION_THRESHOLD,
    **extra: Any,
) -> RunResult:
    if article is not None and slug:
        publish_stage.save_draft(
            article, slug=slug, cover_path=cover_path, drafts_dir=paths.drafts_dir,
            failures=failures,
        )
    record_failure(
        breaker, f"{error}: {slug or cluster_id or 'run'}", now=now, threshold=threshold,
        kind=kind, rejection_threshold=rejection_threshold,
    )
    save_breaker(breaker, paths.breaker)
    if breaker.get("open"):
        publish_stage.write_issue(breaker, paths.issue, now=now)
    return self_finish(
        status, error, exit_code=exit_code,
        slug=slug, cluster_id=cluster_id, category=(chosen or {}).get("category"),
        failures=failures or [], failure_kind=kind, **extra,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m pipeline.run", description="Run the GamersXpress pipeline once.")
    parser.add_argument("--dry-run", action="store_true", help="use sample data and mock providers")
    parser.add_argument("--dry-run-scenario", choices=dryrun_stage.SCENARIOS, default="pass")
    parser.add_argument("--dry-run-dir", default=None, help="directory for dry-run state (default: a temp dir)")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    result = run(
        config_path=args.config,
        dry_run=args.dry_run,
        scenario=args.dry_run_scenario,
        dry_run_dir=args.dry_run_dir,
    )
    print(f"run {result.status} (exit {result.exit_code})" + (f": {result.error}" if result.error else ""))
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
