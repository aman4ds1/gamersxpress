import datetime as dt
import json
from pathlib import Path

import pytest
import yaml

import dryrun
import facts
import providers
import publish
import run as run_module
import write as write_module
import score

NOW = dt.datetime(2026, 10, 9, 12, tzinfo=dt.timezone.utc)
STUB_CHECKS = lambda text, slug: (True, "stub")  # noqa: E731


@pytest.fixture(autouse=True)
def _clear_config_cache():
    """Tests that write temporary config files must not reuse a cached parse."""
    providers.clear_config_cache()
    yield
    providers.clear_config_cache()


def item(title, link, *, owner, tier=1, age_hours=1):
    """An ingest item in the same shape :func:`dryrun.sample_pool` emits."""
    return {
        "title": title,
        "link": link,
        "source_name": f"{owner} outlet",
        "tier": tier,
        "owner": owner,
        "region": "us",
        "published": (NOW - dt.timedelta(hours=age_hours)).isoformat(),
        "age_hours": float(age_hours),
    }


def ingest_fn_for(items):
    """Stub ingest stage that returns ``items`` instead of running feeds."""

    def ingest_fn(config_path=None, output_dir=None, cache_path=None, health_path=None):
        return {"items": items}

    return ingest_fn


def make_paths(tmp_path):
    return run_module.default_paths(dry_run=True, dry_run_dir=str(tmp_path / "state"))


def run_once(tmp_path, **overrides):
    kwargs = dict(
        paths=make_paths(tmp_path),
        now=NOW,
        env={},
        link_checker=lambda url: 200,
        site_checks=STUB_CHECKS,
    )
    kwargs.update(overrides)
    return run_module.run(**kwargs)


def test_pass_scenario_completes_and_publishes(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status == "completed"
    assert result.exit_code == 0
    assert result.run_state.writer_family == "google"
    assert result.run_state.verifier_family == "mistral"
    assert result.report["slug"] == dryrun.SAMPLE_SLUG

    state = tmp_path / "state"
    article_path = state / "articles" / f"{dryrun.SAMPLE_SLUG}.md"
    assert article_path.is_file()
    text = article_path.read_text(encoding="utf-8")
    assert dryrun.SAMPLE_TITLE.lower() in text.lower()
    assert "/covers/" in text

    log = publish.load_log(state / "published-log.json")
    assert len(log["articles"]) == 1
    assert log["articles"][0]["slug"] == dryrun.SAMPLE_SLUG

    seen = json.loads((state / "seen.json").read_text(encoding="utf-8"))
    assert result.report["cluster_id"] in seen["clusters"]

    breaker = json.loads((state / "breaker.json").read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False


@pytest.mark.parametrize("mode", facts.CONFIRMATION_MODES)
@pytest.mark.parametrize(
    "scenario,status,code",
    [("pass", "completed", 0), ("fail-verify", "failed", 3), ("fail-gate", "failed", 3)],
)
def test_dry_run_scenarios_hold_in_every_confirmation_mode(monkeypatch, tmp_path, mode, scenario, status, code):
    real = facts.load_config

    def load(path=None):
        config = real(path)
        config.setdefault("facts", {})["confirmation_mode"] = mode
        return config

    monkeypatch.setattr(facts, "load_config", load)
    result = run_once(tmp_path, dry_run=True, scenario=scenario)
    assert result.status == status
    assert result.exit_code == code


def test_fail_verify_writes_draft_and_counts_failure(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="fail-verify")
    assert result.status == "failed"
    assert result.exit_code == 3
    assert "article_rejected" in result.error  # dry-run verifier rejects, it does not fail to produce output
    assert result.report["error"] == result.error
    state = tmp_path / "state"
    drafts = list((state / "drafts").glob("*/article.md"))
    assert drafts, "expected a draft after verify failure"
    assert not list((state / "articles").glob("*.md"))
    breaker = json.loads((state / "breaker.json").read_text(encoding="utf-8"))
    assert breaker["consecutive_rejections"] == 1 and breaker["consecutive_failures"] == 0
    assert any("article_rejected" in entry for entry in breaker["recent_failures"])
    assert result.report["failure_kind"] == "rejection"


def test_fail_gate_exits_3_and_counts_a_rejection_not_a_fault(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="fail-gate")
    assert result.status == "failed"
    assert result.exit_code == 3
    assert "publish gates failed" in result.error
    state = tmp_path / "state"
    drafts = list((state / "drafts").glob("*/article.md"))
    assert drafts and len(drafts) == 1
    assert not list((state / "articles").glob("*.md"))
    breaker = json.loads((state / "breaker.json").read_text(encoding="utf-8"))
    assert breaker["consecutive_rejections"] == 1 and breaker["consecutive_failures"] == 0


def _no_attempt_limit_config(tmp_path):
    """The real config with the failed-story attempt limit off.

    The breaker tests open the breaker by failing the one dry-run sample story
    ``breaker_threshold`` times; with the limit on, that story would stop being
    retried after ``cluster.failed_max_attempts`` failures.
    """
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    config.setdefault("cluster", {})["failed_max_attempts"] = 0
    path = tmp_path / "config-no-attempt-limit.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return str(path)


def test_breaker_opens_after_the_configured_number_of_story_rejections_and_pauses(tmp_path):
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    threshold = int(config["safety"]["rejection_threshold"])
    assert threshold > int(config["safety"]["breaker_threshold"])
    for index in range(threshold):
        # Advance past the 24h failed-story cooldown so the same story is retried.
        result = run_once(tmp_path, dry_run=True, scenario="fail-gate", now=NOW + dt.timedelta(hours=25 * index),
                          config_path=_no_attempt_limit_config(tmp_path))
    assert result.status == "failed"
    assert result.exit_code == 3
    breaker = json.loads((tmp_path / "state" / "breaker.json").read_text(encoding="utf-8"))
    assert breaker["open"] is True
    assert breaker["consecutive_rejections"] == threshold and breaker["consecutive_failures"] == 0
    issue = tmp_path / "state" / "reports" / "issue.md"
    assert issue.is_file()
    issue_text = issue.read_text(encoding="utf-8")
    assert "circuit breaker" in issue_text.lower()
    assert dryrun.SAMPLE_SLUG in issue_text

    paused = run_once(tmp_path, dry_run=True, scenario="fail-gate")
    assert paused.status == "paused"
    assert paused.exit_code == 0
    breaker = json.loads((tmp_path / "state" / "breaker.json").read_text(encoding="utf-8"))
    assert breaker["consecutive_rejections"] == threshold


def test_story_rejections_below_their_own_threshold_never_pause_publishing(tmp_path):
    # 2026-12-11: five different stories rejected in a row (three short drafts, one verifier
    # rejection) opened the breaker and paused publishing for 11 hours although nothing was broken.
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    for index in range(int(config["safety"]["breaker_threshold"])):
        result = run_once(tmp_path, dry_run=True, scenario="fail-gate", now=NOW + dt.timedelta(hours=25 * index),
                          config_path=_no_attempt_limit_config(tmp_path))
    assert result.status == "failed"
    breaker = _breaker(tmp_path)
    assert breaker["open"] is False and breaker["consecutive_failures"] == 0
    threshold = int(config["safety"]["breaker_threshold"])
    published = run_once(tmp_path, dry_run=True, scenario="pass", now=NOW + dt.timedelta(hours=25 * threshold),
                         config_path=_no_attempt_limit_config(tmp_path))
    assert published.status == "completed", published.report.get("failures")
    assert _breaker(tmp_path)["consecutive_rejections"] == 0, "a publish clears the rejection count"


def _breaker(tmp_path):
    return json.loads((tmp_path / "state" / "breaker.json").read_text(encoding="utf-8"))


def _open_breaker(tmp_path):
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    for index in range(int(config["safety"]["rejection_threshold"])):
        opened = NOW + dt.timedelta(hours=25 * index)
        run_once(tmp_path, dry_run=True, scenario="fail-gate", now=opened, config_path=_no_attempt_limit_config(tmp_path))
    return opened + dt.timedelta(hours=1)  # the next hourly run


def test_opening_the_breaker_stamps_the_alert_time_so_the_next_paused_run_stays_quiet(tmp_path):
    after = _open_breaker(tmp_path)
    assert _breaker(tmp_path)["open"] is True and _breaker(tmp_path)["last_paused_alert"]
    paused = run_once(tmp_path, dry_run=True, scenario="fail-gate", now=after)
    assert paused.status == "paused"
    assert paused.report["breaker_reminder"] is False


def test_a_paused_run_reminds_once_a_day_while_the_breaker_stays_open(tmp_path):
    after = _open_breaker(tmp_path)
    later = after + dt.timedelta(hours=25)
    reminded = run_once(tmp_path, dry_run=True, scenario="fail-gate", now=later)
    assert reminded.report["breaker_reminder"] is True
    assert _breaker(tmp_path)["last_paused_alert"] == later.isoformat()
    again = run_once(tmp_path, dry_run=True, scenario="fail-gate", now=later + dt.timedelta(hours=1))
    assert again.report["breaker_reminder"] is False
    next_day = run_once(tmp_path, dry_run=True, scenario="fail-gate", now=later + dt.timedelta(hours=25))
    assert next_day.report["breaker_reminder"] is True


def test_an_open_breaker_without_a_reminder_time_reminds_at_once(tmp_path):
    after = _open_breaker(tmp_path)
    data = _breaker(tmp_path)
    data.pop("last_paused_alert")
    (tmp_path / "state" / "breaker.json").write_text(json.dumps(data), encoding="utf-8")
    assert run_once(tmp_path, dry_run=True, scenario="fail-gate", now=after).report["breaker_reminder"] is True


def test_the_failure_report_carries_the_breaker_limit(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="fail-gate")
    assert isinstance(result.report["breaker_threshold"], int)


def test_paused_env_stops_run_without_writing_state(tmp_path):
    result = run_once(tmp_path, dry_run=True, env={"PAUSED": "true"})
    assert result.status == "paused"
    assert result.exit_code == 0
    state = tmp_path / "state"
    assert not (state / "pool.json").exists()
    assert not (state / "breaker.json").exists()


def test_daily_cap_stops_run(tmp_path):
    paths = make_paths(tmp_path)
    today = NOW.date().isoformat()
    publish.save_log(
        {"articles": [
            {"published_at": f"{today}T08:00:00+00:00"},
            {"published_at": f"{today}T09:00:00+00:00"},
        ]},
        paths.log,
    )
    result = run_module.run(paths=paths, now=NOW, env={"DAILY_CAP": "2"}, dry_run=True,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    assert result.status == "paused"
    assert "daily cap" in result.error


def test_invalid_publish_mode_is_config_error(tmp_path):
    result = run_once(tmp_path, dry_run=True, env={"PUBLISH_MODE": "live"})
    assert result.status == "failed"
    assert result.exit_code == 1
    assert "PUBLISH_MODE" in result.error


def test_breaker_resets_on_success(tmp_path):
    for index in range(2):
        # Advance past the 24h failed-story cooldown so the same story is retried.
        run_once(tmp_path, dry_run=True, scenario="fail-gate", now=NOW + dt.timedelta(hours=25 * index))
    result = run_once(tmp_path, dry_run=True, scenario="pass", now=NOW + dt.timedelta(hours=50))
    assert result.status == "completed"
    breaker = json.loads((tmp_path / "state" / "breaker.json").read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False


def test_rate_limit_skips_with_exit_2_and_leaves_breaker_unchanged(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 2, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )

    def rate_limited(*_args, **_kwargs):
        raise run_module.SkipRun("provider rate limited")

    result = run_once(tmp_path, dry_run=True, generate=rate_limited)
    assert result.status == "skipped"
    assert result.exit_code == 2
    assert "provider rate limited" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 2
    assert breaker["open"] is False
    assert not list((tmp_path / "state" / "articles").glob("*.md"))


def test_unknown_writer_family_exits_3_and_increments_breaker(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 1, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )

    def unknown_family(*_args, **_kwargs):
        raise run_module.MissingWriterFamilyError("no writer family is recorded on RunState")

    result = run_once(tmp_path, dry_run=True, generate=unknown_family)
    assert result.status == "failed"
    assert result.exit_code == 3
    assert "no writer family" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 2
    assert breaker["open"] is False


def test_nothing_to_cover_when_cluster_seen(tmp_path):
    paths = make_paths(tmp_path)
    cluster_id = run_module.cluster.cluster_id_for_urls(["https://a.example/1", "https://b.example/1"])
    run_module.cluster.save_seen(
        {
            "clusters": {
                cluster_id: {
                    "first_seen": NOW.isoformat(),
                    "last_seen": NOW.isoformat(),
                    "member_urls": ["https://a.example/1", "https://b.example/1"],
                }
            }
        },
        paths.seen,
    )
    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    assert result.status == "nothing"
    assert result.exit_code == 0
    assert not list((tmp_path / "state" / "articles").glob("*.md"))


def test_score_and_cluster_stages_write_pool(tmp_path):
    paths = make_paths(tmp_path)
    run_module.run(paths=paths, now=NOW, env={}, dry_run=True, scenario="pass",
                   link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    pool = run_module.cluster.load_pool(paths.pool)
    assert len(pool["items"]) == 2
    assert pool["updated_at"] == NOW.isoformat()


def test_main_dry_run_cli_returns_zero():
    assert run_module.main(["--dry-run", "--dry-run-scenario", "pass"]) == 0


# --- failed-story tracking ---------------------------------------------------


def failed_entries(paths):
    if not paths.failed.exists():
        return {}
    return json.loads(paths.failed.read_text(encoding="utf-8"))["stories"]


def test_gate_failure_counts_one_attempt(tmp_path):
    paths = make_paths(tmp_path)
    run_module.run(paths=paths, now=NOW, env={}, dry_run=True, scenario="fail-gate",
                   link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    entries = failed_entries(paths)
    assert len(entries) == 1
    entry = next(iter(entries.values()))
    assert entry["attempt_count"] == 1
    assert entry["failure_reason"] == "gate failure"
    assert entry["last_attempt"] == NOW.isoformat()


def test_verify_rejection_counts_article_rejected(tmp_path):
    paths = make_paths(tmp_path)
    run_module.run(paths=paths, now=NOW, env={}, dry_run=True, scenario="fail-verify",
                   link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    entry = next(iter(failed_entries(paths).values()))
    assert entry["attempt_count"] == 1
    assert entry["failure_reason"] == "article_rejected"


def test_provider_outage_does_not_count_as_attempt(tmp_path):
    paths = make_paths(tmp_path)

    def outage(*_args, **_kwargs):
        raise run_module.SkipRun("provider outage")

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=outage,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    assert result.status == "skipped"
    assert failed_entries(paths) == {}


def test_dropped_story_does_not_count_as_attempt(tmp_path):
    paths = make_paths(tmp_path)

    def no_facts(*_args, **_kwargs):
        raise run_module.facts_stage.UnconfirmedStory("no confirmed facts")

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, facts_fn=no_facts,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    assert result.status == "nothing"
    assert failed_entries(paths) == {}


def test_later_pass_removes_story_from_failed_list(tmp_path):
    paths = make_paths(tmp_path)
    run_module.run(paths=paths, now=NOW, env={}, dry_run=True, scenario="fail-gate",
                   link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    assert failed_entries(paths)
    run_module.run(paths=paths, now=NOW, env={}, dry_run=True, scenario="pass",
                   link_checker=lambda url: 200, site_checks=STUB_CHECKS)
    assert failed_entries(paths) == {}


# --- candidate search ---------------------------------------------------------


def run_with_items(tmp_path, items, *, now=None, config_path=None, **overrides):
    kwargs = dict(
        paths=make_paths(tmp_path),
        now=now or NOW,
        env={},
        ingest_fn=ingest_fn_for(items),
        gather_fn=lambda chosen, output_dir=None, id=None: dryrun.sample_gathered(id, now or NOW),
        generate=dryrun.make_generate("pass"),
        link_checker=lambda url: 200,
        site_checks=STUB_CHECKS,
    )
    if config_path is not None:
        kwargs["config_path"] = str(config_path)
    kwargs.update(overrides)
    return run_module.run(**kwargs)


def latest_candidates_report(paths):
    files = sorted(paths.reports_dir.glob("candidates-*.json"))
    assert files, "expected a candidates report under data/reports"
    return json.loads(files[-1].read_text(encoding="utf-8"))


def test_unconfirmed_first_then_confirmed_publishes_second(tmp_path):
    paths = make_paths(tmp_path)
    first = [
        item("Call of Duty game returns to a modern campaign", "https://a.example/1", owner="owner-a"),
        item("Call of Duty game returns to a modern campaign", "https://a.example/2", owner="owner-b"),
    ]
    second = [
        # Older than the first story so the CoD cluster (fresh, itself two-tier-1)
        # is picked first and its failure is what the loop records; the sample is
        # still fresh enough to publish once the first candidate is dropped.
        item(dryrun.SAMPLE_TITLE, "https://b.example/1", owner="owner-c", age_hours=12),
        item(dryrun.SAMPLE_TITLE, "https://b.example/2", owner="owner-d", age_hours=12),
    ]

    def facts_fn(gathered, *, id, output_dir, generate, run_state, now, title, entities, **kwargs):
        if str(title).startswith("Call of Duty"):
            raise run_module.facts_stage.UnconfirmedStory(f"single voice: {title}")
        return run_module.facts_stage.facts(
            gathered, id=id, output_dir=output_dir, generate=generate,
            run_state=run_state, now=now, title=title, entities=entities,
        )

    result = run_with_items(
        tmp_path, first + second,
        facts_fn=facts_fn,
    )
    assert result.status == "completed"
    assert result.exit_code == 0
    assert list(paths.articles_dir.glob("*.md"))

    # The unconfirmed candidate is recorded keyed by its member-URL hash, not
    # as a writer/failed story attempt.
    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert failed["stories"] == {}
    first_id = run_module.cluster.cluster_id_for_urls(["https://a.example/1", "https://a.example/2"])
    assert first_id in failed["unconfirmed"]
    assert failed["unconfirmed"][first_id]["reason"] == "unconfirmed"
    assert failed["unconfirmed"][first_id]["last_attempt"] == NOW.isoformat()

    report = latest_candidates_report(paths)
    assert report["outcome"] == "story chosen"
    assert [c["title"] for c in report["candidates"]] == [
        first[0]["title"], second[0]["title"],
    ]
    assert report["candidates"][0]["confirmed"] is False
    assert report["candidates"][0]["reason"] == "unconfirmed"
    assert report["candidates"][1]["confirmed"] is True
    assert report["candidates"][1]["reason"] is None


def test_all_candidates_unconfirmed_is_nothing_without_breaker_change(tmp_path):
    paths = make_paths(tmp_path)
    items = [
        item("Gears of War game film casting announced", "https://c.example/1", owner="owner-c1", age_hours=1),
        item("Gears of War game film casting announced", "https://c.example/4", owner="owner-c4", age_hours=1),
        item("The Legend of Zelda game movie adds a director", "https://c.example/2", owner="owner-c2", age_hours=2),
        item("The Legend of Zelda game movie adds a director", "https://c.example/5", owner="owner-c5", age_hours=2),
        item("Rocket League introduces a new game mode", "https://c.example/3", owner="owner-c3", age_hours=3),
        item("Rocket League introduces a new game mode", "https://c.example/6", owner="owner-c6", age_hours=3),
    ]

    def always_unconfirmed(gathered, *, id=None, output_dir=None, generate=None,
                           run_state=None, now=None, title=None, entities=None, **kwargs):
        raise run_module.facts_stage.UnconfirmedStory(f"not confirmed: {title}")

    result = run_with_items(tmp_path, items, facts_fn=always_unconfirmed)
    assert result.status == "nothing"
    assert result.exit_code == 0
    assert not list(paths.articles_dir.glob("*.md"))

    # Nothing-to-cover never touches the breaker.
    if paths.breaker.exists():
        breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
        assert breaker["consecutive_failures"] == 0
        assert breaker["open"] is False

    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert len(failed["unconfirmed"]) == 3
    assert all(entry["reason"] == "unconfirmed" for entry in failed["unconfirmed"].values())
    assert failed["stories"] == {}

    report = latest_candidates_report(paths)
    assert report["outcome"] == "no confirmed story"
    assert len(report["candidates"]) == 3
    assert all(c["confirmed"] is False for c in report["candidates"])
    assert all(c["reason"] == "unconfirmed" for c in report["candidates"])


def test_rules_retries_only_take_the_slots_fresh_stories_leave(tmp_path, monkeypatch):
    paths = make_paths(tmp_path)
    titles = ["Gears of War game film casting announced", "Rocket League introduces a new game mode"]
    stories = [
        [item(title, f"https://c.example/{index}{side}", owner=f"owner-{index}{side}", age_hours=index + 1)
         for side in "ab"]
        for index, title in enumerate(titles)
    ]

    def always_unconfirmed(gathered, *, id=None, output_dir=None, generate=None,
                           run_state=None, now=None, title=None, entities=None, **kwargs):
        raise run_module.facts_stage.UnconfirmedStory(f"not confirmed: {title}")

    def tried(items):
        run_with_items(tmp_path, items, facts_fn=always_unconfirmed)
        return [entry["title"] for entry in latest_candidates_report(paths)["candidates"]]

    assert tried(stories[0]) == titles[:1]
    # The newer, blocked story would score first; as a retry it goes last.
    monkeypatch.setattr(run_module.cluster, "CONFIRMATION_RULES", "newer")
    assert tried(stories[0] + stories[1]) == [titles[1], titles[0]]


def test_unconfirmed_cluster_skipped_until_membership_changes(tmp_path):
    paths = make_paths(tmp_path)
    base = [
        item("Nintendo Switch 2 passes 20 million sold", "https://n.example/1", owner="owner-n1"),
        item("Nintendo Switch 2 passes 20 million sold", "https://n.example/2", owner="owner-n2"),
    ]
    calls = {"gather": 0, "facts": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        calls["gather"] += 1
        return dryrun.sample_gathered(id, NOW)

    def always_unconfirmed(gathered, *, id=None, output_dir=None, generate=None,
                           run_state=None, now=None, title=None, entities=None, **kwargs):
        calls["facts"] += 1
        raise run_module.facts_stage.UnconfirmedStory(f"not confirmed: {title}")

    def run_ingest(items, now=NOW):
        return run_with_items(tmp_path, items, now=now, gather_fn=gather_fn,
                              facts_fn=always_unconfirmed)

    result = run_ingest(base)
    assert result.status == "nothing"
    first_id = run_module.cluster.cluster_id_for_urls(["https://n.example/1", "https://n.example/2"])
    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert first_id in failed["unconfirmed"]
    assert calls["gather"] == 1

    # Same membership within the failed cooldown: skipped, no model call.
    result = run_ingest(base, now=NOW + dt.timedelta(hours=1))
    assert result.status == "nothing"
    assert calls["gather"] == 1, "an unchanged unconfirmed cluster must not be retried"

    # A new member changes the membership hash, so the story is re-evaluated.
    grew = base + [item("Nintendo Switch 2 passes 20 million sold", "https://n.example/3", owner="owner-n3")]
    result = run_ingest(grew, now=NOW + dt.timedelta(hours=2))
    assert result.status == "nothing"
    assert calls["gather"] == 2
    second_id = run_module.cluster.cluster_id_for_urls(
        ["https://n.example/1", "https://n.example/2", "https://n.example/3"]
    )
    assert second_id != first_id
    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert first_id in failed["unconfirmed"]
    assert second_id in failed["unconfirmed"]


def test_model_call_budget_stops_candidate_attempts(tmp_path):
    paths = make_paths(tmp_path)
    config_path = tmp_path / "config.yaml"
    source_config = Path(run_module.__file__).resolve().parent / "config.yaml"
    config = yaml.safe_load(source_config.read_text(encoding="utf-8"))
    config.setdefault("score", {})["model_call_budget"] = 1
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")

    items = [
        item("Halo returns to Xbox Game Pass", "https://h.example/1", owner="owner-h1", age_hours=1),
        item("A new Titanfall game campaign is in development", "https://t.example/1", owner="owner-t1", age_hours=2),
        item("Halo returns to Xbox Game Pass", "https://h.example/2", owner="owner-h2", age_hours=1),
        item("A new Titanfall game campaign is in development", "https://t.example/2", owner="owner-t2", age_hours=2),
    ]
    calls = {"gather": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        calls["gather"] += 1
        return dryrun.sample_gathered(id, NOW)

    def unconfirmed_after_one_call(gathered, *, id=None, output_dir=None, generate=None,
                                   run_state=None, now=None, title=None, entities=None, **kwargs):
        generation = providers.Generation("fast", "mock", "mock-fast", "google", "{}")
        (run_state or providers.RunState()).record(generation)
        raise run_module.facts_stage.UnconfirmedStory(f"not confirmed: {title}")

    result = run_with_items(
        tmp_path, items, config_path=config_path,
        gather_fn=gather_fn, facts_fn=unconfirmed_after_one_call,
    )
    assert result.status == "nothing"
    assert result.exit_code == 0
    assert calls["gather"] == 1, "the second candidate must not be gathered once the budget is spent"

    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert len(failed["unconfirmed"]) == 1, "only the first candidate was attempted"

    report = latest_candidates_report(paths)
    assert report["outcome"] == "no confirmed story"
    assert [c["reason"] for c in report["candidates"]] == ["unconfirmed", "model budget spent"]
    assert report["candidates"][0]["model_calls"] == 1
    assert report["candidates"][0]["confirmed"] is False
    assert report["candidates"][1]["confirmed"] is None
    assert report["candidates"][1]["model_calls"] == 1
    assert report["candidates"][1]["title"] == items[1]["title"]


def test_corroborated_cluster_below_min_score_is_tried(tmp_path):
    paths = make_paths(tmp_path)
    # Two tier-2 owners, 48h old: 15 + 2*10 (owners) + 10 (corroboration)
    # + 10 (two-day) = 55. That clears min_score_corroborated (55) but sits
    # below the 65 min_score a single-source story would need.
    items = [
        item("A quiet game story from two outlets", "https://p.example/1",
             owner="owner-p1", tier=2, age_hours=48),
        item("A quiet game story from two outlets", "https://p.example/2",
             owner="owner-p2", tier=2, age_hours=48),
    ]
    calls = {"gather": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        calls["gather"] += 1
        return dryrun.sample_gathered(id, NOW)

    def always_unconfirmed(gathered, *, id=None, output_dir=None, generate=None,
                           run_state=None, now=None, title=None, entities=None, **kwargs):
        raise run_module.facts_stage.UnconfirmedStory(f"not confirmed: {title}")

    result = run_with_items(tmp_path, items, gather_fn=gather_fn, facts_fn=always_unconfirmed)

    assert result.status == "nothing"
    assert calls["gather"] == 1, "a corroborated cluster scoring 55 must be tried"
    report = latest_candidates_report(paths)
    assert [c["title"] for c in report["candidates"]] == [items[0]["title"]]
    assert report["candidates"][0]["score"] == 55
    assert report["candidates"][0]["owners"] == ["owner-p1", "owner-p2"]


def test_single_source_below_min_score_is_not_tried(tmp_path):
    paths = make_paths(tmp_path)
    # One tier-1 source, 50h old: 40 + 10 (owner) + 10 (corroboration) = 60,
    # below the 65 a single-source story needs, so it is never gathered.
    items = [
        item("A quiet game story from one outlet", "https://s.example/1",
             owner="owner-s1", age_hours=50),
    ]
    calls = {"gather": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        calls["gather"] += 1
        return dryrun.sample_gathered(id, NOW)

    result = run_with_items(tmp_path, items, gather_fn=gather_fn)

    assert result.status == "nothing"
    assert result.exit_code == 0
    assert calls["gather"] == 0, "a single-source story scoring 60 must not be tried"
    assert not list(paths.reports_dir.glob("candidates-*.json"))


def test_only_below_threshold_clusters_is_nothing_to_cover(tmp_path):
    paths = make_paths(tmp_path)
    items = [
        item("A quiet game story from one outlet", "https://s.example/1",
             owner="owner-s1", age_hours=50),
        item("Rocket League introduces a new game mode", "https://s.example/2",
             owner="owner-s2", age_hours=52),
    ]
    calls = {"gather": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        calls["gather"] += 1
        return dryrun.sample_gathered(id, NOW)

    result = run_with_items(tmp_path, items, gather_fn=gather_fn)

    assert result.status == "nothing"
    assert result.exit_code == 0
    assert result.error == "no story scored high enough"
    assert calls["gather"] == 0
    assert not list(paths.articles_dir.glob("*.md"))


# --- one repair attempt ------------------------------------------------------

UNSUPPORTED = "Nvidia will ship the card next month."
NEW_CLAIM = "The card includes a free game bundle."


def verdict_json(*unsupported):
    return json.dumps({
        "clauses": [
            {"clause": clause, "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"}
            for clause in unsupported
        ],
        "unsupported_claims": [],
        "rumors_stated_as_fact": [],
        "unsupported_regional": [],
        "costs_described_as_received": [],
        "invented_labels": [],
        "category_claims": [],
    })


def repair_generate(writer_outputs, verifier_outputs, calls):
    """Stub generate that returns the nth writer/verifier output, recording prompts."""

    def generate(role, prompt, json_schema=None, *, run_state=None, **kwargs):
        if role == "verifier" and "groups" in ((json_schema or {}).get("properties") or {}):
            # The fact-grouping call is not the article verifier: answer it with
            # no groups so it neither consumes a verifier output nor shifts calls.
            generation = providers.Generation(role, "mock", "mock-group", "mistral", {"groups": []})
            if run_state is not None:
                run_state.record(generation)
            return generation
        if role == "writer" and json_schema is run_module.social_stage.SCHEMA:
            # The social-drafts call (stage 13) is not an article draft: answer it
            # without consuming a writer output or counting as a writer call.
            generation = providers.Generation(role, "mock", "mock-social", "anthropic", {})
            if run_state is not None:
                run_state.record(generation)
            return generation
        if role == "fast":
            properties = (json_schema or {}).get("properties", {})
            value = (
                dryrun._claims_json(dryrun._prompt_source_url(prompt))
                if "claims" in properties
                else dryrun._seo_json()
            )
            family = "google"
        elif role == "writer":
            value = writer_outputs[min(calls["writer"], len(writer_outputs) - 1)]
            calls["writer"] += 1
            calls["writer_prompts"].append(prompt)
            family = "google"
        elif role == "verifier":
            value = verifier_outputs[min(calls["verifier"], len(verifier_outputs) - 1)]
            calls["verifier"] += 1
            family = "mistral"
        else:
            raise AssertionError(f"unexpected role {role!r}")
        generation = providers.Generation(role, "mock", f"mock-{role}", family, value)
        if run_state is not None:
            run_state.record(generation)
        return generation

    return generate


def repair_calls():
    return {"writer": 0, "verifier": 0, "writer_prompts": []}


def verify_report_file(paths, result):
    return json.loads(
        (paths.reports_dir / f"verify-{result.report['cluster_id']}.json").read_text(encoding="utf-8")
    )


def test_repair_removing_flagged_clause_passes_and_is_recorded(tmp_path):
    paths = make_paths(tmp_path)
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    repaired = dryrun.sample_body()
    calls = repair_calls()
    generate = repair_generate([original, repaired], [verdict_json(UNSUPPORTED), verdict_json()], calls)

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)

    assert result.status == "completed"
    assert result.exit_code == 0
    assert calls["writer"] == 2, "one original writer call plus exactly one repair"
    assert calls["verifier"] == 2

    slug = result.report["slug"]
    drafts = paths.drafts_dir / slug
    assert (drafts / "original.md").read_text(encoding="utf-8") == original
    assert (drafts / "repaired.md").read_text(encoding="utf-8") == repaired
    assert UNSUPPORTED in (drafts / "repair-clauses.txt").read_text(encoding="utf-8")

    report = verify_report_file(paths, result)
    assert report["repair"]["attempted"] is True
    assert UNSUPPORTED in report["repair"]["changed_clauses"]
    assert report["repair"]["original_chars"] == len(original)
    assert report["repair"]["repaired_chars"] == len(repaired)

    assert UNSUPPORTED in calls["writer_prompts"][1], "repair prompt names the flagged clause"
    assert repaired in calls["writer_prompts"][1], "repair prompt carries the draft article"


def test_repair_adding_new_unsupported_claim_still_fails(tmp_path):
    paths = make_paths(tmp_path)
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    repaired = dryrun.sample_body() + f"\n\n{NEW_CLAIM}\n"
    calls = repair_calls()
    generate = repair_generate(
        [original, repaired], [verdict_json(UNSUPPORTED), verdict_json(NEW_CLAIM)], calls,
    )

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)

    assert result.status == "failed"
    assert result.exit_code == 3
    assert calls["writer"] == 2

    drafts = paths.drafts_dir / result.report["slug"]
    assert (drafts / "article.md").read_text(encoding="utf-8") == repaired
    assert NEW_CLAIM in result.report["failures"][0]


def _config_without_deletion(tmp_path):
    """The real config with safety.delete_unsupported off, for tests of the writer repair on its own."""
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    config["safety"]["delete_unsupported"] = False
    path = tmp_path / "config-no-delete.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return str(path)


def test_no_second_repair_when_repaired_article_still_fails(tmp_path):
    paths = make_paths(tmp_path)
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    calls = repair_calls()
    generate = repair_generate(
        [original, original], [verdict_json(UNSUPPORTED), verdict_json(UNSUPPORTED)], calls,
    )

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS,
                            config_path=_config_without_deletion(tmp_path))

    assert result.status == "failed"
    assert calls["writer"] == 2, "a failing repair is never repaired a second time"
    assert calls["verifier"] == 2


def test_verifier_output_invalid_does_not_trigger_a_repair(tmp_path):
    paths = make_paths(tmp_path)
    calls = repair_calls()
    generate = repair_generate(
        [dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"], ["not json at all"], calls,
    )

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)

    assert result.status == "failed"
    assert "verifier_output_invalid" in result.error
    assert calls["writer"] == 1
    assert calls["verifier"] == 1

    drafts = paths.drafts_dir / result.report["slug"]
    assert not (drafts / "original.md").exists()
    assert not (drafts / "repaired.md").exists()
    assert verify_report_file(paths, result)["repair"] is None


def test_a_repair_that_leaks_the_facts_sheet_is_rejected(tmp_path):
    paths = make_paths(tmp_path)
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    # The "repair" deletes the flagged sentence but echoes the prompt's facts
    # sheet back into the body, so it is rejected without a second verify call.
    repaired = dryrun.sample_body() + "\n\n## Facts sheet\n\nF1: 'Nvidia confirmed the launch window'\n"
    calls = repair_calls()
    generate = repair_generate([original, repaired], [verdict_json(UNSUPPORTED), verdict_json()], calls)

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS,
                            config_path=_config_without_deletion(tmp_path))

    assert result.status == "failed"
    assert result.exit_code == 3
    assert calls["writer"] == 2
    assert calls["verifier"] == 1, "a rejected repair is never re-verified"
    assert any("repair rejected" in failure for failure in result.report["failures"])

    drafts = paths.drafts_dir / result.report["slug"]
    assert (drafts / "article.md").read_text(encoding="utf-8") == original, "the original draft is kept"
    assert (drafts / "repaired.md").read_text(encoding="utf-8") == repaired, "the rejected repair is kept"

    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_rejections"] == 1, "a rejected repair still counts one rejected story"


def test_after_a_leaking_repair_the_flagged_sentence_is_deleted_from_the_original_draft(tmp_path):
    paths = make_paths(tmp_path)
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    repaired = dryrun.sample_body() + "\n\n## Facts sheet\n\nF1: 'Nvidia confirmed the launch window'\n"
    calls = repair_calls()
    generate = repair_generate([original, repaired], [verdict_json(UNSUPPORTED), verdict_json()], calls)

    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS)

    assert result.status == "completed", result.report.get("failures")
    assert calls["writer"] == 2
    assert calls["verifier"] == 2, "the rejected repair is not verified; the code deletion is"
    published = (paths.articles_dir / f"{result.report['slug']}.md").read_text(encoding="utf-8")
    assert UNSUPPORTED not in published and "Facts sheet" not in published


# --- readiness gate (enough contributing sources and usable claims) ----------


def test_confirmed_but_not_ready_tries_the_next_candidate_and_publishes_it(tmp_path):
    paths = make_paths(tmp_path)
    first = [
        item("Call of Duty game returns to a modern campaign", "https://a.example/1", owner="owner-a"),
        item("Call of Duty game returns to a modern campaign", "https://a.example/2", owner="owner-b"),
    ]
    second = [
        item(dryrun.SAMPLE_TITLE, "https://b.example/1", owner="owner-c", age_hours=12),
        item(dryrun.SAMPLE_TITLE, "https://b.example/2", owner="owner-d", age_hours=12),
    ]

    def facts_fn(gathered, *, id, output_dir, generate, run_state, now, title, entities, **kwargs):
        if str(title).startswith("Call of Duty"):
            # Confirmed (it does not raise) but only one contributing source, so
            # the writer must never see it and the search moves on.
            return {"sources": [{"link": "https://a.example/1"}], "claims": []}
        return run_module.facts_stage.facts(
            gathered, id=id, output_dir=output_dir, generate=generate,
            run_state=run_state, now=now, title=title, entities=entities,
        )

    result = run_with_items(tmp_path, first + second, facts_fn=facts_fn)
    assert result.status == "completed"
    assert result.exit_code == 0
    assert list(paths.articles_dir.glob("*.md"))

    first_id = run_module.cluster.cluster_id_for_urls(["https://a.example/1", "https://a.example/2"])
    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert failed["stories"] == {}
    assert failed["unconfirmed"][first_id]["reason"] == "insufficient sources"

    report = latest_candidates_report(paths)
    assert report["outcome"] == "story chosen"
    assert [c["title"] for c in report["candidates"]] == [first[0]["title"], second[0]["title"]]
    assert report["candidates"][0]["confirmed"] is True
    assert report["candidates"][0]["reason"] == "insufficient sources"
    assert report["candidates"][0]["outcome"] == "not ready"
    assert report["candidates"][1]["confirmed"] is True
    assert report["candidates"][1]["outcome"] == "selected"

    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 0
    assert breaker["open"] is False


def test_not_ready_candidate_does_not_change_the_breaker(tmp_path):
    paths = make_paths(tmp_path)
    items = [
        item("Halo returns to Xbox Game Pass", "https://h.example/1", owner="owner-h1"),
        item("Halo returns to Xbox Game Pass", "https://h.example/2", owner="owner-h2"),
    ]

    def facts_fn(gathered, *, id, output_dir, generate, run_state, now, title, entities, **kwargs):
        return {"sources": [{"link": "https://h.example/1"}], "claims": []}

    result = run_with_items(tmp_path, items, facts_fn=facts_fn)
    assert result.status == "nothing"
    assert result.exit_code == 0
    assert not list(paths.articles_dir.glob("*.md"))

    if paths.breaker.exists():
        breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
        assert breaker["consecutive_failures"] == 0
        assert breaker["open"] is False

    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert len(failed["unconfirmed"]) == 1
    assert next(iter(failed["unconfirmed"].values()))["reason"] == "insufficient sources"

    report = latest_candidates_report(paths)
    assert report["outcome"] == "no confirmed story"
    assert report["candidates"][0]["confirmed"] is True
    assert report["candidates"][0]["reason"] == "insufficient sources"


def test_confirmed_but_too_few_usable_facts_is_not_ready(tmp_path):
    paths = make_paths(tmp_path)
    items = [
        item("Halo returns to Xbox Game Pass", "https://h.example/1", owner="owner-h1"),
        item("Halo returns to Xbox Game Pass", "https://h.example/2", owner="owner-h2"),
    ]

    def facts_fn(gathered, *, id, output_dir, generate, run_state, now, title, entities, **kwargs):
        # Two contributing sources but only one writer-ready claim (an opinion
        # never counts): not ready, so no article is written.
        return {
            "sources": [
                {"link": "https://h.example/1", "owner": "owner-h1"},
                {"link": "https://h.example/2", "owner": "owner-h2"},
            ],
            "claims": [{"kind": "confirmed"}, {"kind": "opinion"}],
        }

    result = run_with_items(tmp_path, items, facts_fn=facts_fn)
    assert result.status == "nothing"
    assert not list(paths.articles_dir.glob("*.md"))
    failed = json.loads(paths.failed.read_text(encoding="utf-8"))
    assert next(iter(failed["unconfirmed"].values()))["reason"] == "too few facts"


def test_eligibility_and_readiness_agree_on_owner_floor():
    # The score-stage eligibility gate and the run's post-gather readiness check
    # both call cluster.distinct_owners, so for the same set of sources they give
    # the same verdict: two outlets under one publisher are rejected by both, a
    # tier-1 source plus an outlet from a different owner is accepted by both.
    claims = [{"kind": "confirmed"}] * 6
    one_owner_items = [
        {"link": "https://a.example/1", "owner": "sony", "tier": 1},
        {"link": "https://b.example/1", "owner": "sony", "tier": 2},
    ]
    one_owner_cluster = {"id": "c1", "title": "Nvidia announces RTX 5090",
                         "items": one_owner_items, "tiers": [1, 2],
                         "owners": ["sony"], "entities": ["nvidia"]}
    assert score.ineligible_reason(one_owner_cluster, [], 2, 2) == "too few independent owners"
    ready, reason = run_module._facts_readiness(
        {"sources": one_owner_items, "claims": claims},
        min_sources=2, min_claims=6, min_distinct_owners=2,
    )
    assert (ready, reason) == (False, "too few independent owners")

    two_owner_items = [
        {"link": "https://a.example/1", "owner": "microsoft", "tier": 1},
        {"link": "https://b.example/1", "owner": "sony", "tier": 2},
    ]
    two_owner_cluster = {"id": "c2", "title": "Nvidia announces RTX 5090",
                         "items": two_owner_items, "tiers": [1, 2],
                         "owners": ["microsoft", "sony"], "entities": ["nvidia"]}
    assert score.ineligible_reason(two_owner_cluster, [], 2, 2) is None
    ready, reason = run_module._facts_readiness(
        {"sources": two_owner_items, "claims": claims},
        min_sources=2, min_claims=6, min_distinct_owners=2,
    )
    assert (ready, reason) == (True, None)


# --- post-gather source floor, item exclusion, observability -----------------


def test_candidate_with_one_usable_source_is_rejected_without_model_calls(tmp_path):
    paths = make_paths(tmp_path)
    items = [
        item("Halo returns to Xbox Game Pass", "https://h.example/1", owner="owner-h1"),
        item("Halo returns to Xbox Game Pass", "https://h.example/2", owner="owner-h2"),
    ]
    facts_calls = []

    def gather_fn(chosen, *, output_dir=None, id=None):
        return {
            "id": id,
            "gathered_at": NOW.isoformat(),
            "sources": [
                {"link": "https://h.example/1", "final_url": "https://h.example/1",
                 "source_name": "owner-h1 outlet", "tier": 1, "owner": "owner-h1",
                 "region": "us", "status": "ok", "text": "x" * 500, "error": None},
                {"link": "https://h.example/2", "final_url": "https://h.example/2",
                 "source_name": "owner-h2 outlet", "tier": 1, "owner": "owner-h2",
                 "region": "us", "status": "fetch-error", "text": "", "error": "boom"},
            ],
        }

    def facts_fn(*args, **kwargs):
        facts_calls.append(1)
        raise AssertionError("facts must not run for a candidate with too few usable sources")

    result = run_with_items(tmp_path, items, gather_fn=gather_fn, facts_fn=facts_fn)
    assert result.status == "nothing"
    assert result.exit_code == 0
    assert facts_calls == []
    assert result.run_state.calls == 0, "the readiness gate must spend no model calls"

    report = latest_candidates_report(paths)
    entry = report["candidates"][0]
    assert entry["reason"] == "insufficient sources"
    assert entry["outcome"] == "not ready"
    assert entry["confirmed"] is False
    assert entry["model_calls"] == 0


def test_excluded_headline_items_never_cluster(tmp_path):
    paths = make_paths(tmp_path)
    excluded = "Best deals on gaming PCs this week"
    items = [
        item(excluded, "https://d.example/1", owner="owner-d1"),
        item(excluded, "https://d.example/2", owner="owner-d2"),
        item(dryrun.SAMPLE_TITLE, "https://s.example/1", owner="owner-s1"),
        item(dryrun.SAMPLE_TITLE, "https://s.example/2", owner="owner-s2"),
    ]
    result = run_with_items(tmp_path, items)
    assert result.status == "completed"
    report = latest_candidates_report(paths)
    assert [c["title"] for c in report["candidates"]] == [dryrun.SAMPLE_TITLE]
    assert excluded not in [s["title"] for s in report["skipped"]]


def test_last_run_and_candidates_report_carry_timings_and_model_calls(tmp_path):
    paths = make_paths(tmp_path)
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status == "completed"

    report = json.loads(paths.last_run.read_text(encoding="utf-8"))
    expected_stages = {"ingest", "cluster", "score", "gather", "facts", "write", "verify", "seo", "gates", "publish"}
    assert expected_stages <= set(report["timings"])
    assert all(isinstance(value, (int, float)) for value in report["timings"].values())
    assert report["model_calls"] == result.run_state.calls
    assert report["model_calls"] >= 1

    candidates = latest_candidates_report(paths)
    assert "timings" in candidates
    # The candidates report is written when the story is chosen, before the
    # writer/verifier/SEO calls, so it can only report the calls spent so far.
    assert 1 <= candidates["model_calls"] <= result.run_state.calls


def test_dry_run_writes_fetch_health_per_domain(tmp_path):
    paths = make_paths(tmp_path)
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status == "completed"
    health = json.loads(paths.fetch_health.read_text(encoding="utf-8"))
    assert "a.example" in health["domains"]
    assert health["domains"]["a.example"]["successes"] == 1


def test_run_reattributes_wire_item_to_the_link_owner(tmp_path):
    config_path = tmp_path / "config.yaml"
    config = {
        "sources": [
            {"name": "Xbox Wire", "site": "https://news.xbox.com",
             "feed_url": "https://news.xbox.com/feed", "tier": 1, "owner": "microsoft",
             "region": "us", "categories": ["xbox"], "topic": "gaming"},
            {"name": "IGN", "site": "https://www.ign.com",
             "feed_url": "https://www.ign.com/feed", "tier": 2, "owner": "ign-entertainment",
             "region": "us", "categories": ["gaming-news"], "topic": "gaming"},
        ],
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    paths = make_paths(tmp_path)
    items = [{
        "title": "IGN reports a new game", "link": "https://www.ign.com/articles/x",
        "source_name": "Xbox Wire", "tier": 1, "owner": "microsoft", "region": "us",
        "published": NOW.isoformat(), "age_hours": 1.0,
        "source_domain": "xbox.com", "discovered_via": "Xbox Wire", "fetchable": True,
    }]
    run_module.run(
        paths=paths, now=NOW, env={}, config_path=str(config_path),
        ingest_fn=ingest_fn_for(items),
        gather_fn=lambda chosen, output_dir=None, id=None: dryrun.sample_gathered(id, NOW),
        generate=dryrun.make_generate("pass"),
        link_checker=lambda url: 200, site_checks=STUB_CHECKS,
    )
    stored = json.loads(paths.pool.read_text(encoding="utf-8"))["items"][0]
    assert stored["source_name"] == "IGN"
    assert stored["tier"] == 2
    assert stored["discovered_via"] == "Xbox Wire"


def test_post_gather_redirect_to_unconfigured_domain_cannot_confirm(tmp_path):
    config_path = tmp_path / "config.yaml"
    config = {
        "sources": [
            {"name": "Xbox Wire", "site": "https://news.xbox.com",
             "feed_url": "https://news.xbox.com/feed", "tier": 1, "owner": "microsoft",
             "region": "us", "categories": ["xbox"], "topic": "gaming"},
            {"name": "PlayStation Blog", "site": "https://blog.playstation.com",
             "feed_url": "https://blog.playstation.com/feed", "tier": 1, "owner": "sony",
             "region": "us", "categories": ["playstation"], "topic": "gaming"},
        ],
    }
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    paths = make_paths(tmp_path)
    headline = "Xbox Wire and PlayStation Blog share a new story"
    items = [
        {"title": headline, "link": "https://news.xbox.com/a", "source_name": "Xbox Wire",
         "tier": 1, "owner": "microsoft", "region": "us", "published": NOW.isoformat(),
         "age_hours": 1.0, "source_domain": "xbox.com", "discovered_via": "Xbox Wire",
         "fetchable": True},
        {"title": headline, "link": "https://blog.playstation.com/b",
         "source_name": "PlayStation Blog", "tier": 1, "owner": "sony", "region": "us",
         "published": NOW.isoformat(), "age_hours": 1.0, "source_domain": "playstation.com",
         "discovered_via": "PlayStation Blog", "fetchable": True},
    ]

    def gather_fn(chosen, *, output_dir=None, id=None):
        # Both pages finally resolve to domains we do not configure, so the
        # post-gather re-attribution (by final_url) demotes each to tier 3.
        # Tier 3 never counts, so the candidate cannot confirm and is rejected
        # before any model call.
        return {
            "id": id, "gathered_at": NOW.isoformat(),
            "sources": [
                {"link": "https://news.xbox.com/a",
                 "final_url": "https://mirrorblog.example/a", "source_name": "Xbox Wire",
                 "tier": 1, "owner": "microsoft", "region": "us", "status": "ok",
                 "text": "x" * 500, "error": None, "fetchable": True},
                {"link": "https://blog.playstation.com/b",
                 "final_url": "https://otherblog.example/b", "source_name": "PlayStation Blog",
                 "tier": 1, "owner": "sony", "region": "us", "status": "ok",
                 "text": "x" * 500, "error": None, "fetchable": True},
            ],
        }

    result = run_module.run(
        paths=paths, now=NOW, env={}, config_path=str(config_path),
        ingest_fn=ingest_fn_for(items),
        gather_fn=gather_fn,
        generate=dryrun.make_generate("pass"),
        link_checker=lambda url: 200, site_checks=STUB_CHECKS,
    )
    assert result.status == "nothing"
    assert result.exit_code == 0
    assert result.run_state.calls == 0, "a demoted story must spend no model calls"
    report = latest_candidates_report(paths)
    assert report["candidates"][0]["reason"] == "insufficient sources"
    assert report["candidates"][0]["outcome"] == "not ready"


# --- model budget stopped mid-extraction --------------------------------------


def budget_config(tmp_path, budget):
    source_config = Path(run_module.__file__).resolve().parent / "config.yaml"
    config = yaml.safe_load(source_config.read_text(encoding="utf-8"))
    config.setdefault("score", {})["model_call_budget"] = budget
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return config_path


def unconfirmed_records(paths):
    if not paths.failed.exists():
        return {}
    return json.loads(paths.failed.read_text(encoding="utf-8")).get("unconfirmed", {})


def test_budget_truncated_unconfirmed_is_incomplete_and_not_remembered(tmp_path):
    paths = make_paths(tmp_path)
    config_path = budget_config(tmp_path, 1)
    items = [
        item("Halo returns to Xbox Game Pass", "https://h.example/1", owner="owner-h1", age_hours=1),
        item("A new Titanfall game campaign is in development", "https://t.example/1", owner="owner-t1", age_hours=2),
        item("Halo returns to Xbox Game Pass", "https://h.example/2", owner="owner-h2", age_hours=1),
        item("A new Titanfall game campaign is in development", "https://t.example/2", owner="owner-t2", age_hours=2),
    ]
    calls = {"gather": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        calls["gather"] += 1
        return dryrun.sample_gathered(id, NOW)

    def budget_truncated(gathered, *, id=None, output_dir=None, generate=None,
                         run_state=None, now=None, title=None, entities=None, **kwargs):
        generation = providers.Generation("fast", "mock", "mock-fast", "google", "{}")
        (run_state or providers.RunState()).record(generation)
        raise run_module.facts_stage.UnconfirmedStory(
            f"budget: {title}", budget_truncated=True
        )

    first = run_with_items(
        tmp_path, items, config_path=config_path,
        gather_fn=gather_fn, facts_fn=budget_truncated,
    )
    assert first.status == "nothing"
    assert first.exit_code == 0
    assert calls["gather"] == 1, "the search stops once the budget is spent"
    # A budget-truncated candidate is NOT remembered as a failed/unconfirmed
    # story, and never touches the breaker.
    assert unconfirmed_records(paths) == {}
    if paths.breaker.exists():
        assert json.loads(paths.breaker.read_text(encoding="utf-8"))["consecutive_failures"] == 0
    report = latest_candidates_report(paths)
    assert report["candidates"][0]["outcome"] == "incomplete"
    assert report["candidates"][0]["reason"] == "model budget spent mid-extraction"
    assert report["candidates"][0]["confirmed"] is False

    # Because it was never remembered, the unchanged cluster is eligible again
    # on the next run (and is gathered once more).
    calls["gather"] = 0
    second = run_with_items(
        tmp_path, items, now=NOW + dt.timedelta(hours=1), config_path=config_path,
        gather_fn=gather_fn, facts_fn=budget_truncated,
    )
    assert second.status == "nothing"
    assert calls["gather"] == 1, "an incomplete cluster must be tried again next run"


def run_limit_config(tmp_path, seconds):
    source_config = Path(run_module.__file__).resolve().parent / "config.yaml"
    config = yaml.safe_load(source_config.read_text(encoding="utf-8"))
    config.setdefault("run", {})["max_total_seconds"] = seconds
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return config_path


def test_run_time_limit_starts_no_new_candidate_and_skips(tmp_path, monkeypatch):
    paths = make_paths(tmp_path)
    config_path = run_limit_config(tmp_path, 1)
    items = [
        item("Halo returns to Xbox Game Pass", "https://h.example/1", owner="owner-h1"),
        item("Halo returns to Xbox Game Pass", "https://h.example/2", owner="owner-h2"),
    ]
    gather_calls = {"n": 0}

    def gather_fn(chosen, *, output_dir=None, id=None):
        gather_calls["n"] += 1
        return dryrun.sample_gathered(id, NOW)

    # First monotonic() reads the run's start; every later read is past the limit.
    ticks = {"n": 0}

    def monotonic():
        ticks["n"] += 1
        return 0.0 if ticks["n"] == 1 else 10_000.0

    monkeypatch.setattr(run_module.time, "monotonic", monotonic)

    result = run_with_items(tmp_path, items, config_path=config_path, gather_fn=gather_fn)

    assert result.status == "skipped"
    assert result.exit_code == 2
    assert result.error == "run time limit"
    assert gather_calls["n"] == 0, "the run limit must stop the run before any candidate is gathered"
    assert not list(paths.articles_dir.glob("*.md"))

    report = latest_candidates_report(paths)
    assert report["outcome"] == "no confirmed story"
    assert report["candidates"][0]["reason"] == "run time limit"

    # A run-time-limit skip, like a provider outage, never touches the breaker.
    if paths.breaker.exists():
        breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
        assert breaker["consecutive_failures"] == 0
        assert breaker["open"] is False


# --- provider/transport errors skip the run (exit 2) without a breaker hit ---


def test_a_provider_error_skips_the_run_without_touching_the_breaker(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 2, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )

    def reset(*_args, **_kwargs):
        raise providers.ProviderError(
            "connection error calling https://api: ConnectionResetError", retryable=True
        )

    result = run_once(tmp_path, dry_run=True, generate=reset)

    assert result.status == "skipped"
    assert result.exit_code == 2
    assert "ConnectionResetError" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 2, "an outage is not counted against the story"
    assert breaker["open"] is False


def test_every_verifier_failing_skips_the_run_without_touching_the_breaker(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 2, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )
    base = repair_generate([dryrun.sample_body()], [verdict_json()], repair_calls())

    def generate(role, prompt, json_schema=None, *, run_state=None, **kwargs):
        if role == "verifier" and json_schema is None:
            raise providers.SkipRun(
                "all providers failed for role 'verifier': truncated response (finish_reason=length)",
                role="verifier",
            )
        return base(role, prompt, json_schema, run_state=run_state, **kwargs)

    result = run_once(tmp_path, dry_run=True, generate=generate)

    assert result.status == "skipped"
    assert result.exit_code == 2
    assert result.report["skip_role"] == "verifier"
    assert result.report["story_title"]
    assert "finish_reason=length" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 2, "no verdict was reached, so nothing is counted"
    assert breaker["open"] is False


def test_a_repair_transport_error_keeps_the_draft_and_skips(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 1, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    calls = repair_calls()
    base = repair_generate([original], [verdict_json(UNSUPPORTED)], calls)

    def generate(role, prompt, json_schema=None, *, run_state=None, **kwargs):
        if role == "writer" and calls["writer"] >= 1:
            # The repair call drops its connection: an outage, not a bad article.
            raise providers.ProviderError("connection reset by peer", retryable=True)
        return base(role, prompt, json_schema, run_state=run_state, **kwargs)

    result = run_module.run(
        paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
        link_checker=lambda url: 200, site_checks=STUB_CHECKS,
    )

    assert result.status == "skipped"
    assert result.exit_code == 2
    assert "connection reset by peer" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 1, "a repair outage never touches the breaker"
    assert breaker["open"] is False

    drafts = list(paths.drafts_dir.glob("*/article.md"))
    assert drafts, "the original draft must be kept when the repair fails"
    assert drafts[0].read_text(encoding="utf-8") == original


def test_a_verifier_transport_error_keeps_the_draft_and_skips(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 2, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )
    draft_text = dryrun.sample_body()
    calls = repair_calls()
    base = repair_generate([draft_text], [verdict_json()], calls)

    def generate(role, prompt, json_schema=None, *, run_state=None, **kwargs):
        if role == "verifier" and "groups" not in ((json_schema or {}).get("properties") or {}):
            # Every provider in the verifier chain drops its connection. (The
            # fact-grouping call shares the verifier role but is not the article
            # verifier, so it is left to the base stub.)
            raise ConnectionResetError(10054, "forcibly closed by the remote host")
        return base(role, prompt, json_schema, run_state=run_state, **kwargs)

    result = run_module.run(
        paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
        link_checker=lambda url: 200, site_checks=STUB_CHECKS,
    )

    assert result.status == "skipped"
    assert result.exit_code == 2
    assert "ConnectionResetError" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 2, "a verifier outage never touches the breaker"
    assert breaker["open"] is False

    drafts = list(paths.drafts_dir.glob("*/article.md"))
    assert drafts, "the draft written before verification must be kept"
    assert drafts[0].read_text(encoding="utf-8") == draft_text

    assert not list(paths.articles_dir.glob("*.md")), "nothing is published on a skip"


def test_a_programming_error_still_fails_and_counts_against_the_breaker(tmp_path):
    paths = make_paths(tmp_path)
    run_module.save_breaker(
        {"consecutive_failures": 1, "last_failure_date": None, "open": False, "recent_failures": []},
        paths.breaker,
    )

    def buggy(*_args, **_kwargs):
        raise TypeError("a real pipeline bug")

    result = run_once(tmp_path, dry_run=True, generate=buggy)

    assert result.status == "failed"
    assert result.exit_code == 3
    assert "TypeError" in result.error
    breaker = json.loads(paths.breaker.read_text(encoding="utf-8"))
    assert breaker["consecutive_failures"] == 2, "a genuine bug is still counted"
    assert breaker["open"] is False


def test_plain_unconfirmed_is_still_remembered(tmp_path):
    paths = make_paths(tmp_path)
    items = [
        item("Nintendo Switch 2 passes 20 million sold", "https://n.example/1", owner="owner-n1"),
        item("Nintendo Switch 2 passes 20 million sold", "https://n.example/2", owner="owner-n2"),
    ]

    def always_unconfirmed(gathered, *, id=None, output_dir=None, generate=None,
                           run_state=None, now=None, title=None, entities=None, **kwargs):
        raise run_module.facts_stage.UnconfirmedStory(f"not confirmed: {title}")

    result = run_with_items(tmp_path, items, facts_fn=always_unconfirmed)
    assert result.status == "nothing"
    cluster_id = run_module.cluster.cluster_id_for_urls(
        ["https://n.example/1", "https://n.example/2"]
    )
    assert cluster_id in unconfirmed_records(paths)
    report = latest_candidates_report(paths)
    assert report["candidates"][0]["outcome"] == "dropped"
    assert report["candidates"][0]["reason"] == "unconfirmed"


# --- readiness counts prose, not raw text length ------------------------------


def test_countable_sources_use_body_status_not_raw_length():
    nav_shell = {
        "link": "https://nav.example/1", "status": "ok", "tier": 1,
        "text": "x" * 5000, "body_status": "headline_only",
        "prose_chars": 0, "prose_lines": 0,
    }
    body = {
        "link": "https://body.example/2", "status": "ok", "tier": 1,
        "text": "short but real prose", "body_status": "ok",
        "prose_chars": 450, "prose_lines": 4,
    }
    usable = run_module._countable_gathered_sources({"sources": [nav_shell, body]})
    assert [source["link"] for source in usable] == ["https://body.example/2"]


def test_countable_sources_fall_back_to_length_without_a_body_status():
    legacy = {"link": "https://legacy.example/1", "status": "ok", "tier": 1, "text": "y" * 500}
    assert run_module._source_body_ok(legacy) is True
    assert run_module._source_body_ok({**legacy, "text": "too short"}) is False


# --- a single-origin story is a labeled draft, never auto-published -----------------


def single_origin_run(tmp_path, *, mark):
    paths = make_paths(tmp_path)
    items = [
        item(dryrun.SAMPLE_TITLE, "https://b.example/1", owner="owner-c", age_hours=12),
        item(dryrun.SAMPLE_TITLE, "https://b.example/2", owner="owner-d", age_hours=12),
    ]
    writer_prompts: list[str] = []
    real_generate = dryrun.make_generate("pass")

    def generate(role, prompt, json_schema=None, *, run_state=None, **kwargs):
        if role == "writer":
            writer_prompts.append(prompt)
        return real_generate(role, prompt, json_schema, run_state=run_state, **kwargs)

    def facts_fn(gathered, *, id, output_dir, generate, run_state, now, title, entities, **kwargs):
        sheet = run_module.facts_stage.facts(
            gathered, id=id, output_dir=output_dir, generate=generate,
            run_state=run_state, now=now, title=title, entities=entities,
        )
        if mark:
            sheet["confirmation"] = {
                **sheet["confirmation"], "rule": "single-origin",
                "single_origin": {"origin": "ana ruiz", "speaker": "Ana Ruiz", "owners": ["c", "d"], "outlets": ["Alpha", "Beta"]},
            }
        return sheet

    result = run_with_items(
        tmp_path, items, env={"PUBLISH_MODE": "auto"}, facts_fn=facts_fn, generate=generate,
    )
    report = json.loads(paths.last_run.read_text(encoding="utf-8"))
    article = next(paths.articles_dir.glob("*.md")).read_text(encoding="utf-8")
    return result, report, article, writer_prompts


def test_a_single_origin_story_run_in_auto_mode_comes_out_as_a_labeled_draft(tmp_path):
    result, report, article, prompts = single_origin_run(tmp_path, mark=True)
    assert result.status == "completed"
    assert report["mode"] == "draft"
    assert report["verification"] == "single-origin"
    assert "verification: single-origin" in article
    # The writer was told to attribute everything to the one source.
    assert any("rests on one named source, Ana Ruiz" in prompt for prompt in prompts)


def test_an_ordinary_story_run_in_auto_mode_stays_auto_with_no_label(tmp_path):
    result, report, article, prompts = single_origin_run(tmp_path, mark=False)
    assert result.status == "completed"
    assert report["mode"] == "auto"
    assert report["verification"] is None
    assert "verification:" not in article
    assert not any("rests on one named source" in prompt for prompt in prompts)


def test_verify_failure_names_the_sentence_of_an_unmatched_number(tmp_path):
    real_verify = run_module.verify_stage.verify

    def verify(*args, **kwargs):
        report = real_verify(*args, **kwargs)
        report.passed = False
        report.failure_reason = "article_rejected"
        report.unmatched_numbers = ["30"]
        report.unmatched_detail = [{"raw": "30", "sentence": "It sold 30 copies."}]
        return report

    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify)
    assert result.status == "failed"
    assert 'number "30" not in the facts: "It sold 30 copies."' in result.report["failures"]
    assert "30" not in result.report["failures"]


def test_repair_prompt_gets_the_code_checks_reason(tmp_path):
    real_verify = run_module.verify_stage.verify
    clause = "Polygon and Eurogamer reported on the launch."
    calls = []

    def verify(*args, **kwargs):
        report = real_verify(*args, **kwargs)
        report.passed = False
        report.failure_reason = "article_rejected"
        report.unsupported = [clause]
        report.unsupported_detail = [{"clause": clause, "reason": "only says which outlets covered it"}]
        return report

    def repair(draft, flagged_clauses, facts, **kwargs):
        calls.append(flagged_clauses)
        return providers.Generation("writer", "gemini", "g", "google", draft)

    run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=repair)
    assert calls == [[{"clause": clause, "reason": "only says which outlets covered it"}]]


def test_a_failed_story_is_recorded_with_the_urls_of_its_cluster(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="fail-verify")
    assert result.status == "failed"
    failed = json.loads(make_paths(tmp_path).failed.read_text(encoding="utf-8"))
    entry = next(iter(failed["stories"].values()))
    assert entry["attempt_count"] == 1
    assert entry["member_urls"]
    assert all(url.startswith("https://") for url in entry["member_urls"])
    assert entry["member_urls"] == sorted(entry["member_urls"])


def test_member_urls_lists_the_links_of_the_chosen_cluster():
    chosen = {"items": [{"link": "https://a.example/1"}, {"link": ""}, {"title": "no link"},
                        {"link": "https://b.example/2"}]}
    assert run_module._member_urls(chosen) == ["https://a.example/1", "https://b.example/2"]
    assert run_module._member_urls(None) == []


def test_a_story_that_passes_clears_its_earlier_failures_by_url(tmp_path):
    paths = make_paths(tmp_path)
    paths.failed.parent.mkdir(parents=True, exist_ok=True)
    # An earlier failure of this story, recorded under entities that no longer match.
    paths.failed.write_text(json.dumps({"stories": {"old key": {
        "attempt_count": 1, "last_attempt": NOW.isoformat(), "story_type": "review",
        "primary_entities": ["unrelated one", "unrelated two"],
        "member_urls": ["https://a.example/1"],
    }}}), encoding="utf-8")
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status == "completed"
    assert json.loads(paths.failed.read_text(encoding="utf-8"))["stories"] == {}


def test_a_blocked_topic_story_is_skipped_with_its_reason(tmp_path):
    paths = make_paths(tmp_path)
    lawsuit = "Xbox studio faces lawsuit from a former contributor"
    items = [
        item(lawsuit, "https://l.example/1", owner="owner-l1"),
        item(lawsuit, "https://l.example/2", owner="owner-l2"),
        item(dryrun.SAMPLE_TITLE, "https://s.example/1", owner="owner-s1"),
        item(dryrun.SAMPLE_TITLE, "https://s.example/2", owner="owner-s2"),
    ]
    result = run_with_items(tmp_path, items)
    assert result.status == "completed"
    report = latest_candidates_report(paths)
    assert [c["title"] for c in report["candidates"]] == [dryrun.SAMPLE_TITLE]
    skipped = {entry["title"]: entry["reason"] for entry in report["skipped"]}
    assert skipped[lawsuit].startswith("blocked topic: lawsuits_and_regulation (")


def test_a_story_with_one_blocked_headline_is_still_blocked_under_a_neutral_seed(tmp_path):
    # Real headlines, links and sources for one story: Eurogamer's (the seed) says Nexus
    # Mods "won't ban AI mods outright", VGC's says "despite community backlash". The
    # topic is judged on the cluster, not item by item at ingest or on the seed alone,
    # so the neutral headline must not let the backlash story through.
    paths = make_paths(tmp_path)
    neutral = "Nexus Mods introduces new AI disclosure rules, but won't ban AI mods outright"
    blocked = "Nexus Mods rules out full AI ban despite community backlash"
    items = [
        {**item(neutral, "https://eurogamer.net/nexus-mods-gen-ai-disclosure-rules", owner="ign-entertainment",
                tier=2), "source_name": "Eurogamer"},
        {**item(blocked, "https://videogameschronicle.com/news/nexus-mods-rules-out-full-ai-ban-despite-community-backlash/",
                owner="1981-media", tier=2), "source_name": "VGC"},
        item(dryrun.SAMPLE_TITLE, "https://s.example/1", owner="owner-s1"),
        item(dryrun.SAMPLE_TITLE, "https://s.example/2", owner="owner-s2"),
    ]
    result = run_with_items(tmp_path, items)
    assert result.status == "completed"
    report = latest_candidates_report(paths)
    assert [c["title"] for c in report["candidates"]] == [dryrun.SAMPLE_TITLE]
    skipped = [entry for entry in report["skipped"] if "Nexus Mods" in entry["title"]]
    assert len(skipped) == 1
    assert skipped[0]["title"] == neutral  # the seed is the neutral headline
    assert skipped[0]["source_count"] == 2
    assert skipped[0]["reason"].startswith("blocked topic: backlash_and_controversy (")


def _config_with_topics(tmp_path, blocked_topics, **score_overrides):
    source_config = Path(run_module.__file__).resolve().parent / "config.yaml"
    config = yaml.safe_load(source_config.read_text(encoding="utf-8"))
    config.setdefault("score", {})["blocked_topics"] = blocked_topics
    config["score"].update(score_overrides)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return config_path


#: Relevant through the "cpu" keyword, but not about gaming.
CPU_LAYOFFS_TITLE = "Intel lays off 500 staff in its CPU division"
CPU_LAYOFFS_ITEMS = [
    (CPU_LAYOFFS_TITLE, "https://l.example/1", "owner-l1"),
    (CPU_LAYOFFS_TITLE, "https://l.example/2", "owner-l2"),
]


def _tried_titles(tmp_path):
    return [c["title"] for c in latest_candidates_report(make_paths(tmp_path))["candidates"]]


def test_layoffs_that_are_not_about_gaming_are_skipped_by_the_real_config(tmp_path):
    items = [item(title, link, owner=owner) for title, link, owner in CPU_LAYOFFS_ITEMS] + [
        item(dryrun.SAMPLE_TITLE, "https://s.example/1", owner="owner-s1"),
        item(dryrun.SAMPLE_TITLE, "https://s.example/2", owner="owner-s2"),
    ]
    result = run_with_items(tmp_path, items)
    assert result.status == "completed"
    report = latest_candidates_report(make_paths(tmp_path))
    assert [c["title"] for c in report["candidates"]] == [dryrun.SAMPLE_TITLE]
    skipped = {entry["title"]: entry["reason"] for entry in report["skipped"]}
    assert skipped[CPU_LAYOFFS_TITLE].startswith("blocked topic: labor_and_layoffs (")


def test_layoffs_in_the_gaming_scene_are_tried_as_candidates(tmp_path):
    layoffs = "Xbox studio lays off 100 staff in new round of layoffs"
    items = [item(layoffs, "https://l.example/1", owner="owner-l1"),
             item(layoffs, "https://l.example/2", owner="owner-l2")]
    run_with_items(tmp_path, items)
    # The dry-run stubs cannot confirm a story that is not the sample, but it was tried.
    assert _tried_titles(tmp_path) == [layoffs]


def test_candidate_selection_uses_the_blocked_topics_of_the_runs_config(tmp_path):
    # With no blocked topics in this run's config the CPU layoffs story is tried like any other.
    config_path = _config_with_topics(tmp_path, {})
    items = [item(title, link, owner=owner) for title, link, owner in CPU_LAYOFFS_ITEMS]
    run_with_items(tmp_path, items, config_path=config_path)
    assert _tried_titles(tmp_path) == [CPU_LAYOFFS_TITLE]
    assert latest_candidates_report(make_paths(tmp_path))["skipped"] == []


def test_the_gaming_scene_keywords_of_the_runs_config_decide_what_counts_as_gaming(tmp_path):
    # Making "cpu" a gaming-scene keyword lifts the layoffs block for this run only.
    config = {"labor_and_layoffs": {"unless_gaming": True, "patterns": [r"\blays? off\b"]}}
    items = [item(title, link, owner=owner) for title, link, owner in CPU_LAYOFFS_ITEMS]
    config_path = _config_with_topics(tmp_path, config, gaming_scene_keywords=["cpu"])
    run_with_items(tmp_path, items, config_path=config_path)
    assert _tried_titles(tmp_path) == [CPU_LAYOFFS_TITLE]


def test_a_custom_topic_in_the_runs_config_blocks_and_is_reported(tmp_path):
    config_path = _config_with_topics(tmp_path, {"shake_ups": [r"\bnew round\b"]})
    layoffs = "Xbox studio lays off 100 staff in new round of layoffs"
    items = [item(layoffs, "https://l.example/1", owner="owner-l1"),
             item(layoffs, "https://l.example/2", owner="owner-l2"),
             item(dryrun.SAMPLE_TITLE, "https://s.example/1", owner="owner-s1"),
             item(dryrun.SAMPLE_TITLE, "https://s.example/2", owner="owner-s2")]
    result = run_with_items(tmp_path, items, config_path=config_path)
    assert result.status == "completed"
    report = latest_candidates_report(make_paths(tmp_path))
    assert [c["title"] for c in report["candidates"]] == [dryrun.SAMPLE_TITLE]
    skipped = {entry["title"]: entry["reason"] for entry in report["skipped"]}
    assert skipped[layoffs].startswith("blocked topic: shake_ups (")


def test_the_skipped_report_uses_the_gaming_scene_keywords_of_the_runs_config(tmp_path):
    # With no gaming-scene keywords in this run's config, even Xbox layoffs are not "gaming"
    # for the unless_gaming group: selection skips the story and the report says why.
    layoffs = "Xbox studio lays off 100 staff in new round of layoffs"
    config = {"labor_and_layoffs": {"unless_gaming": True, "patterns": [r"\blays? off\b"]}}
    config_path = _config_with_topics(tmp_path, config, gaming_scene_keywords=[])
    items = [item(layoffs, "https://l.example/1", owner="owner-l1"),
             item(layoffs, "https://l.example/2", owner="owner-l2"),
             item(dryrun.SAMPLE_TITLE, "https://s.example/1", owner="owner-s1"),
             item(dryrun.SAMPLE_TITLE, "https://s.example/2", owner="owner-s2")]
    run_with_items(tmp_path, items, config_path=config_path)
    report = latest_candidates_report(make_paths(tmp_path))
    assert [c["title"] for c in report["candidates"]] == [dryrun.SAMPLE_TITLE]
    skipped = {entry["title"]: entry["reason"] for entry in report["skipped"]}
    assert skipped[layoffs].startswith("blocked topic: labor_and_layoffs (")


def test_both_verifications_get_the_gathered_source_text_for_the_overlap_check(tmp_path):
    real_verify = run_module.verify_stage.verify
    seen = []

    def verify(*args, **kwargs):
        seen.append(kwargs.get("source_texts"))
        report = real_verify(*args, **kwargs)
        report.passed = False
        report.failure_reason = "article_rejected"
        report.unsupported = ["x"]
        return report

    def repair(draft, flagged_clauses, facts, **kwargs):
        return providers.Generation("writer", "gemini", "g", "google", draft)

    run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=repair)
    assert len(seen) == 2
    assert all(texts and all(isinstance(text, str) for text in texts) for texts in seen)


# --- one repair when the publish gates fail on specific sentences -------------------------------

import gates as gates_module  # noqa: E402


def first_long_sentence(article):
    _front, body = gates_module.parse_front_matter(article)
    return next(s for s in gates_module._sentences(body) if len(s) > 50 and not s.lstrip().startswith(("#", "-")))


class GateRig:
    """A gates_fn that fails the first article on a quoted sentence, and a repair that deletes it."""

    def __init__(self, *, first_failures=None, second_passes=True, repair_edit=None):
        self.articles, self.repairs = [], []
        self.first_failures, self.second_passes, self.repair_edit = first_failures, second_passes, repair_edit
        self.real = run_module.gates_stage.run_gates

    def gates(self, article, **kwargs):
        self.articles.append(article)
        if len(self.articles) == 1:
            sentence = first_long_sentence(article)
            self.sentence = sentence
            failures = [f.replace("{S}", sentence[:30]) for f in self.first_failures] if self.first_failures else [f"banned phrase {sentence[:30]!r}"]
            return gates_module.GateResult(passed=False, failures=failures)
        if self.second_passes:
            return self.real(article, **kwargs)
        return gates_module.GateResult(passed=False, failures=["still failing"])

    def repair(self, draft, flagged, facts, **kwargs):
        self.repairs.append(flagged)
        text = self.repair_edit(draft, flagged) if self.repair_edit else draft.replace(flagged[0]["clause"], "").replace("  ", " ")
        return providers.Generation("writer", "gemini", "g", "google", text)


def test_gate_failures_on_specific_sentences_get_one_repair_and_a_second_gate_run(tmp_path):
    rig = GateRig()
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair)
    assert result.status == "completed"
    assert len(rig.repairs) == 1 and len(rig.articles) == 2
    assert [r["clause"] for r in rig.repairs[0]] == [rig.sentence]
    assert rig.sentence in rig.articles[0] and rig.sentence not in rig.articles[1]
    saved = (tmp_path / "state" / "articles" / f"{dryrun.SAMPLE_SLUG}.md").read_text(encoding="utf-8")
    assert rig.sentence not in saved


def test_the_repaired_draft_is_verified_again_before_the_second_gate_run(tmp_path):
    rig, verified = GateRig(), []
    real_verify = run_module.verify_stage.verify

    def verify(draft, *args, **kwargs):
        verified.append((draft, kwargs.get("repair")))
        return real_verify(draft, *args, **kwargs)

    run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair, verify_fn=verify)
    assert len(verified) == 2 and verified[0][1] is None
    assert verified[1][1]["attempted"] is True and verified[1][1]["stage"] == "gates"
    assert rig.sentence not in verified[1][0]


def test_a_failure_no_sentence_is_behind_is_not_repaired(tmp_path):
    rig = GateRig(first_failures=["thin section: Overview (needs at least 2 sentences and 40 words; has 1 and 60)"])
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair)
    assert result.status == "failed" and result.report["error"] == "publish gates failed"
    assert rig.repairs == [] and len(rig.articles) == 1
    assert result.report["failures"] == ["thin section: Overview (needs at least 2 sentences and 40 words; has 1 and 60)"]


def test_one_unfixable_failure_among_fixable_ones_skips_the_repair(tmp_path):
    rig = GateRig(first_failures=["banned phrase '{S}'", "body has 61 words (min 200)"])
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair)
    assert result.status == "failed" and rig.repairs == []


def test_a_repair_that_touches_other_sentences_is_rejected_and_the_gate_failure_stands(tmp_path):
    def tamper(draft, flagged):
        _front, body = gates_module.parse_front_matter(draft)
        other = [x for x in gates_module._sentences(body) if x != flagged[0]["clause"] and len(x) > 50][-1]
        return draft.replace(flagged[0]["clause"], "").replace(other, other.upper())

    rig = GateRig(repair_edit=tamper)
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair)
    assert result.status == "failed" and result.report["error"] == "publish gates failed"
    assert len(rig.repairs) == 1 and len(rig.articles) == 1


def test_a_gate_repair_that_fails_verification_keeps_the_original_failure(tmp_path):
    rig = GateRig()
    real_verify = run_module.verify_stage.verify
    calls = []

    def verify(*args, **kwargs):
        calls.append(1)
        report = real_verify(*args, **kwargs)
        if len(calls) == 2:
            report.passed = False
            report.failure_reason = "article_rejected"
        return report

    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair, verify_fn=verify)
    assert result.status == "failed" and result.report["error"] == "publish gates failed"
    assert len(rig.articles) == 1


def test_when_the_gates_still_fail_after_the_repair_the_run_fails_with_the_new_failures(tmp_path):
    rig = GateRig(second_passes=False)
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair)
    assert result.status == "failed" and result.report["failures"] == ["still failing"]
    assert len(rig.repairs) == 1 and len(rig.articles) == 2


def test_gate_repair_can_be_switched_off_in_the_config(tmp_path):
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    config["safety"]["gate_repair"] = False
    path = tmp_path / "config-off.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    rig = GateRig()
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=rig.repair, config_path=path)
    assert result.status == "failed" and rig.repairs == [] and len(rig.articles) == 1


def test_a_clean_article_never_triggers_a_gate_repair(tmp_path):
    rig = GateRig()
    result = run_once(tmp_path, dry_run=True, scenario="pass", repair_fn=rig.repair)
    assert result.status == "completed" and rig.repairs == []


# --- thin sections are folded before any model repair --------------------------------------------

THIN = "thin section: Why gamers should care (needs at least 2 sentences and 40 words; has 2 and 26)"


class ThinRig:
    """Gates fail the first article on a thin section; the fold is faked to return a known draft."""

    def __init__(self, monkeypatch, *, headings=("Why gamers should care",), second_passes=True):
        self.articles, self.fold_calls = [], []
        self.second_passes = second_passes
        self.real = run_module.gates_stage.run_gates

        def fold(draft, **kwargs):
            self.fold_calls.append(draft)
            return (draft + "\n<!-- folded -->\n", list(headings)) if headings else (draft, [])

        monkeypatch.setattr(run_module.gaterepair_stage, "fold_draft", fold)

    def gates(self, article, **kwargs):
        self.articles.append(article)
        if len(self.articles) == 1:
            return gates_module.GateResult(passed=False, failures=[THIN])
        return self.real(article, **kwargs) if self.second_passes else gates_module.GateResult(passed=False, failures=["still failing"])


def test_a_thin_section_failure_folds_the_draft_and_runs_the_gates_again_without_a_model_repair(tmp_path, monkeypatch):
    rig = ThinRig(monkeypatch)
    repaired = []
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates,
                      repair_fn=lambda *a, **k: repaired.append(1))
    assert result.status == "completed" and repaired == []
    assert len(rig.fold_calls) == 1 and len(rig.articles) == 2
    assert "<!-- folded -->" not in rig.articles[0] and "<!-- folded -->" in rig.articles[1]


def test_the_fold_is_not_tried_for_other_failures(tmp_path, monkeypatch):
    rig = ThinRig(monkeypatch)
    rig.gates = lambda article, **kw: (rig.articles.append(article), gates_module.GateResult(passed=False, failures=["body has 61 words (min 200)"]))[1]
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates)
    assert result.status == "failed" and rig.fold_calls == []


def test_when_nothing_could_be_folded_the_gates_are_not_run_again(tmp_path, monkeypatch):
    rig = ThinRig(monkeypatch, headings=())
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=lambda *a, **k: None)
    assert result.status == "failed" and len(rig.fold_calls) == 1 and len(rig.articles) == 1
    assert result.report["failures"] == [THIN]


def test_a_fold_that_still_fails_reports_the_new_failures(tmp_path, monkeypatch):
    rig = ThinRig(monkeypatch, second_passes=False)
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, repair_fn=lambda *a, **k: None)
    assert result.status == "failed" and result.report["failures"] == ["still failing"]
    assert len(rig.articles) == 2


def test_the_fold_follows_the_gate_repair_switch(tmp_path, monkeypatch):
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    config["safety"]["gate_repair"] = False
    path = tmp_path / "config-off.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    rig = ThinRig(monkeypatch)
    result = run_once(tmp_path, dry_run=True, scenario="pass", gates_fn=rig.gates, config_path=path)
    assert result.status == "failed" and rig.fold_calls == []


# --- a story published some other way is not written again ----------------------------------------


def hand_published(tmp_path, url="https://a.example/1"):
    folder = tmp_path / "state" / "articles"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "published-by-hand.md").write_text(
        "---\ntitle: Published by hand\ncategory: pc\npubDate: 2026-10-08\nentities:\n  - Nvidia\n"
        f"sources:\n  - name: Example A\n    url: {url}\n---\n\n## What happened\n\nBody.\n",
        encoding="utf-8",
    )


def test_a_story_whose_source_is_in_a_published_article_is_not_drafted_again(tmp_path):
    hand_published(tmp_path)
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status != "completed"
    assert not (tmp_path / "state" / "articles" / f"{dryrun.SAMPLE_SLUG}.md").exists()


def test_a_published_article_on_other_sources_does_not_block_an_unrelated_story(tmp_path):
    hand_published(tmp_path, url="https://unrelated.example/story")
    assert run_once(tmp_path, dry_run=True, scenario="pass").status == "completed"


def test_the_article_records_the_pipeline_reads_carry_their_source_urls(tmp_path):
    hand_published(tmp_path)
    records = run_module._article_records(tmp_path / "state" / "articles")
    assert records[0]["sources"] == ["https://a.example/1"] and records[0]["id"] == "published-by-hand"


# --- a real picture for the story ---------------------------------------------------------------------

import images as images_module  # noqa: E402


def sample_jpeg(width=1600, height=700):
    import io as _io
    from PIL import Image as _Image

    buffer = _io.BytesIO()
    image = _Image.new("RGB", (width, height), (30, 70, 150))
    image.paste((240, 240, 240), (0, 0, width // 2, height // 2))  # a white block: a single flat colour would be refused as a blank picture
    image.save(buffer, "JPEG")
    return buffer.getvalue()


def image_step(*, license="Steam store", write=True, calls=None, result=True):
    """An image_fn that stages a real picture the way the Steam step does."""

    def image_fn(*, title, entities, slug, public_dir, category=None, **_sources):
        if calls is not None:
            calls.append({"title": title, "entities": entities, "slug": slug, "public_dir": public_dir, "category": category})
        if not result:
            return None
        path = images_module.Path(public_dir) / "images" / f"{slug}.webp"
        info = images_module.process_image(sample_jpeg(), path) if write else {"width": 1600, "height": 700}
        hero = {"src": f"/images/{slug}.webp", "alt": "Key art for the game from its Steam store page",
                "credit": "Zed Studio", "license": license, "sourceUrl": "https://store.steampowered.com/app/1/",
                "width": info["width"], "height": info["height"]}
        return {"hero": hero, "path": path}

    return image_fn


def saved_article(tmp_path):
    return (tmp_path / "state" / "articles" / f"{dryrun.SAMPLE_SLUG}.md").read_text(encoding="utf-8")


def test_a_story_with_a_hero_is_published_with_the_picture_and_the_front_matter(tmp_path):
    calls = []
    result = run_once(tmp_path, dry_run=True, scenario="pass", image_fn=image_step(calls=calls))
    assert result.status == "completed"
    front = gates_module.parse_front_matter(saved_article(tmp_path))[0]
    assert front["hero"]["license"] == "Steam store" and front["hero"]["src"] == f"/images/{dryrun.SAMPLE_SLUG}.webp"
    assert (tmp_path / "state" / "images" / f"{dryrun.SAMPLE_SLUG}.webp").is_file()
    assert images_module.hero_failures(front["hero"], tmp_path / "state") == []


def test_the_image_step_is_told_the_headline_the_entities_the_slug_and_a_staging_folder(tmp_path):
    calls = []
    run_once(tmp_path, dry_run=True, scenario="pass", image_fn=image_step(calls=calls))
    assert len(calls) == 1 and calls[0]["slug"] == dryrun.SAMPLE_SLUG
    assert calls[0]["title"] and isinstance(calls[0]["entities"], list) and calls[0]["category"]
    assert not calls[0]["public_dir"].exists()   # the staging folder is removed once the run is over


def test_a_story_without_a_picture_publishes_without_a_hero_and_writes_no_images(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="pass", image_fn=image_step(result=False))
    assert result.status == "completed" and "hero" not in gates_module.parse_front_matter(saved_article(tmp_path))[0]
    assert not (tmp_path / "state" / "images").exists()


def test_a_crash_in_the_image_step_never_stops_the_article(tmp_path):
    def broken(**kwargs):
        raise RuntimeError("steam is down")

    result = run_once(tmp_path, dry_run=True, scenario="pass", image_fn=broken)
    assert result.status == "completed" and not (tmp_path / "state" / "images").exists()


def test_a_hero_with_a_license_that_is_not_allowed_fails_the_gates_and_publishes_nothing(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="pass", image_fn=image_step(license="Getty Images"))
    assert result.status == "failed" and result.report["error"] == "publish gates failed"
    assert any("not an allowed license" in failure for failure in result.report["failures"])
    assert not (tmp_path / "state" / "images").exists()


def test_a_hero_whose_picture_was_never_staged_fails_the_gates(tmp_path):
    result = run_once(tmp_path, dry_run=True, scenario="pass", image_fn=image_step(write=False))
    assert result.status == "failed" and any("does not exist" in f for f in result.report["failures"])


def test_a_dry_run_never_looks_up_a_picture_on_the_network(tmp_path, monkeypatch):
    def boom(**kwargs):
        raise AssertionError("a dry run must not call Steam")

    monkeypatch.setattr(run_module.steam_stage, "find_hero", boom)
    assert run_once(tmp_path, dry_run=True, scenario="pass").status == "completed"


def test_the_default_image_step_is_the_steam_then_commons_lookup_outside_a_dry_run():
    assert run_module.default_image_fn(False) is run_module.find_any_hero
    assert run_module.default_image_fn(True) is run_module._no_image and run_module._no_image(title="x") is None


# --- Steam first, then Commons ---------------------------------------------------------------------------------


def stub_steps(monkeypatch, steam_result, commons_result):
    seen = {"steam": [], "commons": []}

    def steam_find(**kwargs):
        seen["steam"].append(kwargs)
        return steam_result

    def commons_find(**kwargs):
        seen["commons"].append(kwargs)
        return commons_result

    monkeypatch.setattr(run_module.steam_stage, "find_hero", steam_find)
    monkeypatch.setattr(run_module.commons_stage, "find_hero", commons_find)
    return seen


def test_a_story_steam_has_art_for_never_asks_commons(monkeypatch):
    seen = stub_steps(monkeypatch, {"hero": {"license": "Steam store"}}, {"hero": {"license": "CC0"}})
    result = run_module.find_any_hero(title="t", entities=["e"], slug="s", public_dir="p", category="pc")
    assert result["hero"]["license"] == "Steam store" and seen["commons"] == []
    assert seen["steam"] == [{"title": "t", "entities": ["e"], "slug": "s", "public_dir": "p"}]


def test_a_story_steam_has_nothing_for_gets_the_commons_photo_with_its_category(monkeypatch):
    seen = stub_steps(monkeypatch, None, {"hero": {"license": "CC BY 4.0"}})
    result = run_module.find_any_hero(title="t", entities=["e"], slug="s", public_dir="p", category="hardware")
    assert result["hero"]["license"] == "CC BY 4.0"
    assert seen["commons"] == [{"title": "t", "entities": ["e"], "slug": "s", "public_dir": "p", "category": "hardware"}]


def test_when_neither_has_a_picture_the_site_category_picture_is_used(monkeypatch, tmp_path):
    # "p" holds no category pictures, like the temporary folder a real run looks in: the site's own are used
    stub_steps(monkeypatch, None, None)
    result = run_module.find_any_hero(title="t", entities=[], slug="s", public_dir=tmp_path / "p")
    assert result["hero"]["license"] == "Own work" and result["hero"]["src"] == "/images/s.webp"
    assert result["path"] == tmp_path / "p" / "images" / "s.webp" and result["path"].is_file()


def test_a_run_folder_without_category_pictures_gets_a_staged_copy_for_the_gate(monkeypatch, tmp_path):
    # the publish gate looks for <public_dir>/images/<slug>.webp: the site's category picture is copied there
    stub_steps(monkeypatch, None, None)
    result = run_module.find_any_hero(title="t", entities=[], slug="s", public_dir=tmp_path, category="xbox")
    site = run_module.images_stage.PUBLIC_DIR / "images" / "default-xbox.webp"
    assert result["path"] == tmp_path / "images" / "s.webp"
    assert result["path"].read_bytes() == site.read_bytes()


# --- a flagged rumor is deleted in code ---------------------------------------------------------------------------------------

RUMOR = "A rumored mobile spin-off may have been cancelled in 2024."


def rumor_verdict(*rumors, unsupported=()):
    payload = json.loads(verdict_json(*unsupported))
    payload["rumors_stated_as_fact"] = list(rumors)
    return json.dumps(payload)


def run_with_stubs(tmp_path, writer_outputs, verifier_outputs, **kwargs):
    paths = make_paths(tmp_path)
    calls = repair_calls()
    generate = repair_generate(writer_outputs, verifier_outputs, calls)
    result = run_module.run(paths=paths, now=NOW, env={}, dry_run=True, generate=generate,
                            link_checker=lambda url: 200, site_checks=STUB_CHECKS, **kwargs)
    return paths, calls, result


def test_a_flagged_rumor_is_deleted_in_code_and_the_writer_is_not_called_again(tmp_path):
    # The live Nier case: a rumor the story did not need, re-worded by the repair and flagged again.
    original = dryrun.sample_body() + f"\n\n{RUMOR}\n"
    paths, calls, result = run_with_stubs(tmp_path, [original], [rumor_verdict(RUMOR.rstrip(".")), verdict_json()])
    assert result.status == "completed" and result.exit_code == 0
    assert calls["writer"] == 1 and calls["verifier"] == 2, "no writer call for the repair"
    drafts = paths.drafts_dir / result.report["slug"]
    assert (drafts / "original.md").read_text(encoding="utf-8") == original
    repaired = (drafts / "repaired.md").read_text(encoding="utf-8")
    assert RUMOR not in repaired and repaired.rstrip() == dryrun.sample_body().rstrip()
    report = verify_report_file(paths, result)
    assert report["repair"]["attempted"] is True and report["repair"]["deleted_sentences"] == [RUMOR]
    assert report["repair"]["repaired_chars"] == len(repaired) and report["repair"]["original_chars"] == len(original)
    assert RUMOR.rstrip(".") in (drafts / "repair-clauses.txt").read_text(encoding="utf-8")


def test_when_other_clauses_are_flagged_too_the_writer_repairs_only_those_and_never_sees_the_rumor(tmp_path):
    original = dryrun.sample_body() + f"\n\n{RUMOR}\n\n{UNSUPPORTED}\n"
    paths, calls, result = run_with_stubs(
        tmp_path, [original, dryrun.sample_body()],
        [rumor_verdict(RUMOR.rstrip("."), unsupported=[UNSUPPORTED]), verdict_json()],
    )
    assert result.status == "completed" and calls["writer"] == 2 and calls["verifier"] == 2
    assert RUMOR not in calls["writer_prompts"][1] and UNSUPPORTED in calls["writer_prompts"][1]
    assert verify_report_file(paths, result)["repair"]["deleted_sentences"] == [RUMOR]


def test_the_ordinary_repair_records_that_nothing_was_deleted(tmp_path):
    original = dryrun.sample_body() + f"\n\n{UNSUPPORTED}\n"
    paths, calls, result = run_with_stubs(tmp_path, [original, dryrun.sample_body()], [verdict_json(UNSUPPORTED), verdict_json()])
    assert result.status == "completed" and verify_report_file(paths, result)["repair"]["deleted_sentences"] == []


def capture_repair(calls):
    def repair(draft, flagged_clauses, facts, **kwargs):
        calls.append({"draft": draft, "flagged": flagged_clauses})
        return providers.Generation("writer", "gemini", "g", "google", draft)

    return repair


def test_a_rumor_in_the_lead_is_not_deleted_and_the_writer_is_told_why_it_was_flagged(tmp_path):
    body = dryrun.sample_body()
    lead = next(sentence for sentence in run_module.write_stage._sentences(body) if not sentence.startswith("#"))
    seen = []
    _paths, calls, result = run_with_stubs(tmp_path, [body], [rumor_verdict(lead), verdict_json()], repair_fn=capture_repair(seen))
    assert len(seen) == 1 and lead in seen[0]["draft"]
    assert seen[0]["flagged"] == [{"clause": lead, "reason": run_module.verify_stage.LIST_FLAG_REASONS["rumors_stated_as_fact"]}]
    assert "rumor" in seen[0]["flagged"][0]["reason"] and "delete the sentence" in seen[0]["flagged"][0]["reason"]


def test_a_rumor_flag_that_would_gut_the_article_is_left_to_the_writer(tmp_path):
    body = dryrun.sample_body()
    sentences = [s for s in run_module.write_stage._sentences(body) if not s.startswith("#")]
    many = sentences[1:]
    assert len(many) / len(sentences) > run_module.write_stage.DELETE_MAX_SHARE
    seen = []
    run_with_stubs(tmp_path, [body], [rumor_verdict(*many), verdict_json()], repair_fn=capture_repair(seen))
    assert len(seen) == 1 and [item["clause"] for item in seen[0]["flagged"]] == many and seen[0]["draft"] == body


def test_a_trimmed_article_that_still_fails_the_second_check_fails_the_run_without_another_repair(tmp_path):
    original = dryrun.sample_body() + f"\n\n{RUMOR}\n"
    _paths, calls, result = run_with_stubs(tmp_path, [original], [rumor_verdict(RUMOR.rstrip(".")), verdict_json(UNSUPPORTED)])
    assert result.status == "failed" and result.error == "verification failed (article_rejected)"
    assert calls["writer"] == 1 and calls["verifier"] == 2


def test_the_rumor_a_sentence_never_found_in_the_draft_is_still_left_to_the_writer(tmp_path):
    seen = []
    run_with_stubs(tmp_path, [dryrun.sample_body()], [rumor_verdict("A sentence the article never contained at all"), verdict_json()],
                   repair_fn=capture_repair(seen))
    assert len(seen) == 1 and seen[0]["flagged"][0]["clause"] == "A sentence the article never contained at all"


def stub_verify(unsupported, detail):
    real = run_module.verify_stage.verify
    state = {"calls": 0}

    def verify(*args, **kwargs):
        report = real(*args, **kwargs)
        state["calls"] += 1
        if state["calls"] == 1:
            report.passed, report.failure_reason = False, "article_rejected"
            report.unsupported, report.unsupported_detail = list(unsupported), list(detail)
        return report

    return verify


def test_a_flag_that_is_not_a_rumor_is_never_deleted_in_code_even_when_it_has_a_reason(tmp_path):
    clause = "The card is fast. It will ship soon."
    body = dryrun.sample_body() + f"\n\n{clause}\n"
    seen = []
    detail = [{"clause": clause, "reason": "only says which outlets covered it"}]
    run_with_stubs(tmp_path, [body], [verdict_json()], repair_fn=capture_repair(seen), verify_fn=stub_verify([clause], detail))
    assert len(seen) == 1 and clause in seen[0]["draft"]
    assert seen[0]["flagged"] == [{"clause": clause, "reason": "only says which outlets covered it"}]


def test_a_rumor_clause_that_differs_only_in_case_or_punctuation_is_still_taken_off_the_writers_list(tmp_path):
    body = dryrun.sample_body() + f"\n\n{RUMOR}\n"
    seen = []
    clause_in_list = RUMOR.upper().rstrip(".") + "!"          # how another list spelled the same clause
    detail = [{"clause": RUMOR.rstrip("."), "reason": "rumor", "category": "rumors_stated_as_fact"}]
    _paths, calls, result = run_with_stubs(tmp_path, [body], [verdict_json()], repair_fn=capture_repair(seen),
                                           verify_fn=stub_verify([clause_in_list], detail))
    assert seen == [] and calls["writer"] == 1 and result.status == "completed"


# --- sentences still rejected after the repair are deleted in code -------------------------------------------------

def _last_body_sentence(article):
    body = write_module._body_of_article(article)
    sentences = [s for s in write_module._sentences(body) if s and not s.lstrip().startswith("#")]
    return sentences[-1]


def _rejecting_verify(calls, *, unmatched=False):
    """Reject while the first draft's last sentence is present; pass once it is gone."""
    real_verify = run_module.verify_stage.verify
    target = {}

    def verify(article, *args, **kwargs):
        calls.append(article)
        report = real_verify(article, *args, **kwargs)
        target.setdefault("sentence", _last_body_sentence(article))
        if target["sentence"] in article:
            report.passed = False
            report.failure_reason = "article_rejected"
            report.unsupported = [target["sentence"]]
            if unmatched:
                report.unmatched_numbers = ["30"]
        return report

    return verify, target


def _unchanged_repair(draft, flagged_clauses, facts, **kwargs):
    return providers.Generation("writer", "gemini", "g", "google", draft)


def test_a_sentence_the_repair_did_not_fix_is_deleted_and_the_story_publishes(tmp_path):
    calls = []
    verify, target = _rejecting_verify(calls)
    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=_unchanged_repair)
    assert result.status == "completed", result.report.get("failures")
    assert len(calls) == 3  # the draft, the writer's repair, the code deletion
    published = (tmp_path / "state" / "articles" / f"{dryrun.SAMPLE_SLUG}.md").read_text(encoding="utf-8")
    assert target["sentence"] not in published


def test_the_deletion_can_be_switched_off(tmp_path):
    calls = []
    verify, _target = _rejecting_verify(calls)
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    config["safety"]["delete_unsupported"] = False
    path = tmp_path / "config-no-delete.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=_unchanged_repair,
                      config_path=str(path))
    assert result.status == "failed" and len(calls) == 2


def _config_with_safety(tmp_path, **safety):
    config = yaml.safe_load((Path(run_module.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    config["safety"].update(safety)
    path = tmp_path / "config-safety.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return str(path)


def test_a_deletion_that_would_leave_too_few_words_is_skipped_when_the_lengthen_pass_is_off(tmp_path, monkeypatch):
    # GTA 6 on Samsung TVs, 2026-12-11: five sentences deleted in code took a 264-word draft
    # to 163, which could only fail the 200-word gate. With no lengthen pass to add facts
    # back, the deletion is skipped instead.
    calls = []
    verify, target = _rejecting_verify(calls)
    real_limits = run_module.gates_stage.load_content_limits
    monkeypatch.setattr(run_module.gates_stage, "load_content_limits",
                        lambda *a, **k: {**real_limits(*a, **k), "min_words": 100000})
    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=_unchanged_repair,
                      config_path=_config_with_safety(tmp_path, lengthen_short_drafts=False))
    assert result.status == "failed"
    assert len(calls) == 2, "no verifier call is spent on a deletion the gates would refuse"
    failures = " ".join(map(str, result.report.get("failures") or []))
    assert "would leave" in failures and "(min 100000)" in failures


def _floor_just_above_the_trimmed_draft(monkeypatch, calls):
    """A verifier that rejects the draft's last sentence, and a word floor 10 words above
    what deleting it leaves: the Marathon case, 2026-12-17 (one rejected sentence, 193 words
    after deleting it, unused facts still on the sheet)."""
    verify, target = _rejecting_verify(calls)
    # The dry-run writer's draft is the sample body; the floor is set from it before the run,
    # because the gates read their limits once, at the start.
    sample = dryrun.sample_body()
    trimmed, removed = write_module.delete_flagged_sentences(sample, [_last_body_sentence(sample)])
    assert removed, "the sample draft's last sentence can be deleted"
    floor = {"min_words": write_module.body_words(trimmed) + 10}
    real_limits = run_module.gates_stage.load_content_limits
    monkeypatch.setattr(run_module.gates_stage, "load_content_limits",
                        lambda *a, **k: {**real_limits(*a, **k), "min_words": floor["min_words"]})

    def verify_on_the_sample(article, *args, **kwargs):
        if not calls:
            assert _last_body_sentence(article) == _last_body_sentence(sample), "the draft is the dry-run sample"
        return verify(article, *args, **kwargs)

    return verify_on_the_sample, target, floor


def test_a_deletion_below_the_floor_is_lengthened_with_unused_facts_reverified_and_published(tmp_path, monkeypatch):
    calls, seen = [], []
    verify, target, floor = _floor_just_above_the_trimmed_draft(monkeypatch, calls)

    def lengthen(draft, facts, *, words, min_words, **kwargs):
        seen.append((words, min_words))
        assert target["sentence"] not in draft, "the lengthen pass works on the trimmed draft"
        return providers.Generation("writer", "mock", "m", "google",
                                    draft.rstrip() + "\n\n" + dryrun._prose_filler(min_words - words + 12, offset=5000) + "\n")

    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=_unchanged_repair,
                      lengthen_fn=lengthen)
    assert result.status == "completed", result.report.get("failures")
    # delete -> verify -> gates (short) -> lengthen -> verify -> gates
    assert len(calls) == 4, "the draft, the writer's repair, the trimmed draft, the lengthened draft"
    assert len(seen) == 1 and seen[0][1] == floor["min_words"] and seen[0][0] < floor["min_words"]
    published = (tmp_path / "state" / "articles" / f"{dryrun.SAMPLE_SLUG}.md").read_text(encoding="utf-8")
    assert target["sentence"] not in published
    assert write_module.body_words(published) >= floor["min_words"], "the floor stays a hard gate"
    assert _breaker(tmp_path)["consecutive_rejections"] == 0


def test_a_deletion_below_the_floor_with_no_unused_facts_left_is_still_rejected(tmp_path, monkeypatch):
    calls = []
    verify, target, floor = _floor_just_above_the_trimmed_draft(monkeypatch, calls)

    def nothing_to_add(draft, facts, **kwargs):  # the prompt says: no unused fact left, output it unchanged
        return providers.Generation("writer", "mock", "m", "google", draft)

    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=_unchanged_repair,
                      lengthen_fn=nothing_to_add)
    assert result.status == "failed" and result.report["failure_kind"] == "rejection"
    failures = " ".join(map(str, result.report.get("failures") or []))
    assert f"(min {floor['min_words']})" in failures, "it fails on the word floor, never published short"
    assert not (tmp_path / "state" / "articles" / f"{dryrun.SAMPLE_SLUG}.md").exists()


# --- a verified draft short of the word floor gets one lengthen pass ----------------------

SIMPSONS_FAILURES = [
    "body has 195 words (min 200)",
    "check-articles failed: check-articles: 1 article(s) in /tmp/gx-gate-0go508ga\n\n"
    "Article  Title  Desc  Sources  Words  H1  Headings  Status\n"
    "\u2717 the-simpsons-hit-run-remaster-arrives-in-summer-2027: body has 195 words (min 200)\n\n"
    "check-articles: 1 of 1 article(s) failed",
]


def test_only_the_word_floor_counts_as_short_of_words():
    assert run_module._only_short_of_words(SIMPSONS_FAILURES) == (195, 200)
    assert run_module._only_short_of_words([*SIMPSONS_FAILURES, "title is 70 characters"]) is None
    other = SIMPSONS_FAILURES[1].replace("body has 195 words (min 200)", "description is too short")
    assert run_module._only_short_of_words([SIMPSONS_FAILURES[0], other]) is None
    assert run_module._only_short_of_words([]) is None


def test_a_short_verified_draft_is_lengthened_reverified_and_published(tmp_path):
    seen = []

    def lengthen(draft, facts, *, words, min_words, **kwargs):
        seen.append((words, min_words))
        return providers.Generation("writer", "mock", "m", "google", draft.rstrip() + "\n\n" + dryrun._prose_filler(170) + "\n")

    result = run_once(tmp_path, dry_run=True, scenario="fail-gate", lengthen_fn=lengthen)
    assert result.status == "completed", result.report.get("failures")
    assert seen and seen[0][1] == 200
    assert _breaker(tmp_path)["consecutive_rejections"] == 0


def test_a_lengthen_that_changes_the_draft_is_refused_and_the_story_still_fails(tmp_path):
    def rewrite(draft, facts, **kwargs):
        return providers.Generation("writer", "mock", "m", "google", dryrun.sample_body())

    result = run_once(tmp_path, dry_run=True, scenario="fail-gate", lengthen_fn=rewrite)
    assert result.status == "failed" and result.report["failure_kind"] == "rejection"


def test_an_unmatched_number_is_not_deleted_away(tmp_path):
    calls = []
    verify, _target = _rejecting_verify(calls, unmatched=True)
    result = run_once(tmp_path, dry_run=True, scenario="pass", verify_fn=verify, repair_fn=_unchanged_repair)
    assert result.status == "failed" and len(calls) == 2


def test_the_writer_prompt_makes_the_commentary_sections_optional():
    prompt = (Path(run_module.__file__).resolve().parent.parent / "prompts" / "writer.md").read_text(encoding="utf-8")
    assert "What changes for players (optional, rule 22)" in prompt
    assert "never write a sentence to fill a part" in prompt
    # Owner, 2026-12-17: no template headings; the body opens with the lead paragraph.
    assert "Start the body with the lead paragraph, not a heading." in prompt
    assert "Never use a label that would fit any story" in prompt


# --- an official page without readable text counts next to a source with text ----------


def _gathered_source(link, tier, body_status, *, status="ok", fetchable=True):
    return {
        "link": link, "status": status, "tier": tier, "fetchable": fetchable,
        "text": "real prose " * 60 if body_status == "ok" else "Menu | Keep reading",
        "body_status": body_status, "prose_chars": 600 if body_status == "ok" else 0, "prose_lines": 5,
    }


def test_an_official_title_only_page_counts_next_to_one_source_with_text():
    # Warzone Season 1, 2026-11-24..28: Xbox Wire builds its article with JavaScript, so only the
    # title arrives; with KitGuru's full article the story was "not ready" (1 < 2) every day,
    # although the Xbox Wire headline confirms it as a tier-1 source.
    xbox = _gathered_source("https://news.xbox.com/x", 1, "no_body")
    kitguru = _gathered_source("https://kitguru.net/x", 2, "ok")
    assert run_module._readiness_source_count({"sources": [kitguru, xbox]}) == 2


def test_title_only_pages_never_count_alone_and_only_official_ones_count_at_all():
    xbox = _gathered_source("https://news.xbox.com/x", 1, "no_body")
    shell = _gathered_source("https://outlet.example/x", 2, "headline_only")
    body = _gathered_source("https://kitguru.net/x", 2, "ok")
    assert run_module._readiness_source_count({"sources": [xbox]}) == 0
    assert run_module._readiness_source_count({"sources": [xbox, shell]}) == 0
    assert run_module._readiness_source_count({"sources": [body, shell]}) == 1
    # An official page that failed to download, or whose fetching is disabled, never counts.
    failed = _gathered_source("https://news.xbox.com/y", 1, "no_body", status="fetch-error")
    disabled = _gathered_source("https://news.xbox.com/z", 1, "no_body", status="skipped", fetchable=False)
    assert run_module._readiness_source_count({"sources": [body, failed, disabled]}) == 1


# --- editor pass (owner-approved 2026-12-04) -----------------------------------------------------------------

_EDIT_FRONT = "---\ntitle: T\n---\n"
_EDIT_DRAFT = _EDIT_FRONT + "Acme revealed the Widget on May 2. Acme revealed the Widget on May 2, it said. " * 3


def _writer_generation(family="anthropic", value=_EDIT_DRAFT):
    return providers.Generation(role="writer", provider="p", model="m", family=family, value=value)


def _run_edit(edit_fn):
    state = providers.RunState()
    writer = _writer_generation()
    state.record(writer)
    text, report = run_module._edit_draft(
        _EDIT_DRAFT, {}, writer, run_state=state, generate=None, edit_fn=edit_fn
    )
    return text, report, state


def test_a_clean_edit_from_the_writers_family_is_used():
    edited = _EDIT_FRONT + "Acme revealed the Widget on May 2, it said. " * 5

    def edit_fn(draft, facts, *, run_state, generate):
        generation = _writer_generation(value=edited)
        run_state.record(generation)
        return generation

    text, report, state = _run_edit(edit_fn)
    assert text == edited and report["applied"] is True and report["changed"] is True
    assert state.writer_family == "anthropic"


def test_an_edit_from_another_family_is_refused_and_the_writer_family_restored():
    def edit_fn(draft, facts, *, run_state, generate):
        generation = _writer_generation(family="google", value=_EDIT_DRAFT)
        run_state.record(generation)
        return generation

    text, report, state = _run_edit(edit_fn)
    assert text == _EDIT_DRAFT and report["applied"] is False and "family" in report["reason"]
    # The verifier must still avoid the family that wrote the text it checks.
    assert state.writer_family == "anthropic"


def test_a_failed_or_refused_edit_keeps_the_draft():
    def broken(draft, facts, *, run_state, generate):
        raise providers.SkipRun("every writer provider is down")

    text, report, _state = _run_edit(broken)
    assert text == _EDIT_DRAFT and report["applied"] is False

    def adds_a_number(draft, facts, *, run_state, generate):
        generation = _writer_generation(value=_EDIT_DRAFT.replace("May 2", "May 3"))
        run_state.record(generation)
        return generation

    text, report, _state = _run_edit(adds_a_number)
    assert text == _EDIT_DRAFT and "added numbers" in report["reason"]


def test_the_editor_is_switched_on_in_config():
    config = yaml.safe_load((Path(run_module.__file__).parent / "config.yaml").read_text(encoding="utf-8"))
    assert config["editor"]["enabled"] is True


# --- stage 13: social drafts ---------------------------------------------------------


def test_a_publish_saves_social_drafts_beside_the_state(tmp_path, monkeypatch):
    seen = {}

    def make_drafts(article, *, slug, title, url, generate, now, **kwargs):
        seen.update(slug=slug, url=url, has_body="---" in article)
        return {"slug": slug, "url": url, "x_post": "p", "x_reply": f"r\n{url}", "reddit_title": title,
                "reddit_body": f"- a\n\nFull story: {url}", "model": "claude-haiku-5-5", "family": "anthropic"}

    monkeypatch.setattr(run_module.social_stage, "make_drafts", make_drafts)
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status == "completed"
    assert result.report["social"] == {"made": True, "model": "claude-haiku-5-5", "family": "anthropic"}
    assert seen["slug"] == dryrun.SAMPLE_SLUG and seen["has_body"]
    assert seen["url"] == f"https://gamersxpress.com/news/{dryrun.SAMPLE_SLUG}/"
    saved = tmp_path / "state" / "social" / f"{dryrun.SAMPLE_SLUG}.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["x_post"] == "p"


def test_refused_social_drafts_never_fail_the_run(tmp_path, monkeypatch):
    def make_drafts(*args, **kwargs):
        raise run_module.social_stage.SocialError("x_post: number '2028' is not in the article")

    monkeypatch.setattr(run_module.social_stage, "make_drafts", make_drafts)
    result = run_once(tmp_path, dry_run=True, scenario="pass")
    assert result.status == "completed" and result.exit_code == 0
    assert result.report["social"]["made"] is False and "2028" in result.report["social"]["reason"]
    assert not (tmp_path / "state" / "social").exists()


def test_the_editor_is_told_which_sentences_copy_the_sources():
    # 2026-12-29: two stories were rejected mostly for copied wording, which used up their one repair.
    seen = {}

    def edit_fn(draft, facts, *, run_state, generate, copied=None):
        seen["copied"] = copied
        generation = _writer_generation(value=draft)
        run_state.record(generation)
        return generation

    copied = "Several developers dropped out of the demo festival in October to avoid potential copycats."
    draft = _EDIT_FRONT + copied + " Acme revealed the Widget on May 2."

    def run(source_texts):
        state = providers.RunState()
        writer = _writer_generation(value=draft)
        state.record(writer)
        return run_module._edit_draft(
            draft, {}, writer, run_state=state, generate=None, edit_fn=edit_fn, source_texts=source_texts
        )[1]

    report = run([copied])
    assert seen["copied"] == [copied]
    assert report["copied_before"] == 1 and report["copied_after"] == 1
    assert run(["Nothing in this text matches the draft at all, so there is no copying to report."])["copied_before"] == 0
    assert seen["copied"] is None
