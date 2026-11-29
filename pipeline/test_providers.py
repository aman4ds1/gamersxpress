import http.client
import logging
import os
import time

import pytest

import providers


@pytest.fixture(autouse=True)
def _clear_config_cache():
    """Keep the parsed-config cache from leaking between tests."""
    providers.clear_config_cache()
    yield
    providers.clear_config_cache()


class FakeProvider(providers.Provider):
    def __init__(self, name, results=None, *, env_key=None):
        self.name = name
        self.env_key = env_key or f"{name.upper()}_KEY"
        self.results = list(results or [])
        self.calls = []

    def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
        self.calls.append(
            {
                "model": model,
                "prompt": prompt,
                "api_key": api_key,
                "json_schema": json_schema,
                "options": options,
            }
        )
        if self.results:
            item = self.results.pop(0)
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, providers.Completion):
                return item
            return providers.Completion(text=item, finish_reason="stop")
        return providers.Completion(text="ok", finish_reason="stop")


class FakeOpenAIProvider(providers.OpenAICompatibleProvider):
    """A fake OpenAI-compatible provider, so prompt sizing applies to it."""

    def __init__(self, name, results=None, *, env_key=None):
        self.name = name
        self.env_key = env_key or f"{name.upper()}_KEY"
        self.results = list(results or [])
        self.calls = []

    def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
        self.calls.append(
            {
                "model": model,
                "prompt": prompt,
                "api_key": api_key,
                "json_schema": json_schema,
                "options": dict(options or {}),
            }
        )
        if self.results:
            item = self.results.pop(0)
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, providers.Completion):
                return item
            return providers.Completion(text=item, finish_reason="stop")
        return providers.Completion(text="ok", finish_reason="stop")


def make_config(role_chain, max_attempts=3, role="writer"):
    return {
        "roles": {role: role_chain},
        "retry": {
            "max_attempts": max_attempts,
            "base_delay_seconds": 1,
            "max_delay_seconds": 30,
        },
    }


def chain(*triples):
    return [{"provider": p, "model": m, "family": f} for p, m, f in triples]


def keyed(*names):
    return {f"{name.upper()}_KEY": "k" for name in names}


def test_dry_run_returns_generation_with_family():
    result = providers.generate("writer", "hello", dry_run=True)
    assert isinstance(result, providers.Generation)
    assert result.provider == "mock"
    assert result.model == "claude-haiku-5-5"
    assert result.family == "anthropic"
    assert result.value == "[mock:claude-haiku-5-5] hello"


def test_dry_run_with_schema_returns_dict():
    schema = {
        "type": "object",
        "properties": {"claim": {"type": "string"}, "score": {"type": "integer"}},
        "required": ["claim", "score"],
    }
    result = providers.generate("writer", "hello", schema, dry_run=True)
    assert result.value == {"claim": "mock", "score": 0}


def test_json_schema_result_is_parsed():
    provider = FakeProvider("a", ['{"claim": "x"}'])
    result = providers.generate(
        "writer", "p", {"type": "object"}, config=make_config(chain(("a", "m", "fam"))),
        providers={"a": provider}, env=keyed("a"),
    )
    assert result.value == {"claim": "x"}


def test_code_fences_are_stripped():
    provider = FakeProvider("a", ['```json\n{"ok": true}\n```'])
    result = providers.generate(
        "writer", "p", {"type": "object"}, config=make_config(chain(("a", "m", "fam"))),
        providers={"a": provider}, env=keyed("a"),
    )
    assert result.value == {"ok": True}


def test_generation_reports_provider_model_family():
    provider = FakeProvider("a", ["text"])
    result = providers.generate(
        "writer", "p", config=make_config(chain(("a", "model-from-config", "family-x"))),
        providers={"a": provider}, env=keyed("a"),
    )
    assert (result.provider, result.model, result.family) == ("a", "model-from-config", "family-x")
    assert provider.calls[0]["model"] == "model-from-config"


def test_fallback_on_non_retryable_error():
    first = FakeProvider("a", [providers.ProviderError("bad request", retryable=False)])
    second = FakeProvider("b", ["from-b"])
    sleeps = []
    result = providers.generate(
        "writer", "p", config=make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb"))),
        providers={"a": first, "b": second}, env=keyed("a", "b"),
        sleep=sleeps.append,
    )
    assert result.value == "from-b"
    assert result.provider == "b"
    assert result.family == "fb"
    assert len(result.fallbacks) == 1
    assert "bad request" in result.fallbacks[0]
    assert sleeps == []


def test_retry_then_success_with_backoff():
    provider = FakeProvider(
        "a",
        [
            providers.ProviderError("rate limited", retryable=True),
            providers.ProviderError("server error", retryable=True),
            "done",
        ],
    )
    sleeps = []
    result = providers.generate(
        "writer", "p", config=make_config(chain(("a", "m", "fam")), max_attempts=3),
        providers={"a": provider}, env=keyed("a"), sleep=sleeps.append,
    )
    assert result.value == "done"
    assert sleeps == [1, 2]
    assert len(provider.calls) == 3
    assert result.fallbacks == []


def test_retry_exhausted_then_falls_back():
    first = FakeProvider("a", [providers.ProviderError("429", retryable=True)] * 2)
    second = FakeProvider("b", ["from-b"])
    result = providers.generate(
        "writer", "p", config=make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb")), max_attempts=2),
        providers={"a": first, "b": second}, env=keyed("a", "b"),
        sleep=lambda _delay: None,
    )
    assert result.value == "from-b"
    assert len(first.calls) == 2


# --- busy-status backoff (429/503), jitter, and per-role time budget ---------


def test_busy_status_uses_the_long_backoff_schedule():
    provider = FakeProvider(
        "a",
        [
            providers.ProviderError("429", retryable=True, status=429),
            providers.ProviderError("503", retryable=True, status=503),
            "done",
        ],
    )
    config = make_config(chain(("a", "m", "fam")), max_attempts=3)
    config["retry"].update(
        {"busy_delays_seconds": [10, 30], "jitter_ratio": 0, "total_time_budget_seconds": 90}
    )
    sleeps = []
    result = providers.generate(
        "writer", "p", config=config, providers={"a": provider}, env=keyed("a"),
        sleep=sleeps.append,
    )
    assert result.value == "done"
    assert sleeps == [10, 30]  # not the 1s/2s generic schedule
    assert len(provider.calls) == 3


def test_generic_transient_error_keeps_the_fast_exponential_backoff():
    provider = FakeProvider(
        "a", [providers.ProviderError("500", retryable=True, status=500), "done"]
    )
    config = make_config(chain(("a", "m", "fam")), max_attempts=2)
    config["retry"].update({"busy_delays_seconds": [10, 30], "jitter_ratio": 0})
    sleeps = []
    result = providers.generate(
        "writer", "p", config=config, providers={"a": provider}, env=keyed("a"),
        sleep=sleeps.append,
    )
    assert result.value == "done"
    assert sleeps == [1]


def test_busy_backoff_is_jittered_around_the_base_delay():
    def sleep_for(rand_value):
        provider = FakeProvider(
            "a", [providers.ProviderError("503", retryable=True, status=503), "done"]
        )
        config = make_config(chain(("a", "m", "fam")), max_attempts=2)
        config["retry"].update(
            {"busy_delays_seconds": [10], "jitter_ratio": 0.5, "total_time_budget_seconds": 90}
        )
        sleeps = []
        result = providers.generate(
            "writer", "p", config=config, providers={"a": provider}, env=keyed("a"),
            sleep=sleeps.append, rand=lambda: rand_value,
        )
        assert result.value == "done"
        return sleeps[0]

    assert sleep_for(0.0) == 5.0   # factor 1 - 0.5
    assert sleep_for(0.5) == 10.0  # midpoint: no change
    assert sleep_for(1.0) == 15.0  # factor 1 + 0.5


def test_role_time_budget_caps_total_backoff_and_stops_retrying():
    provider = FakeProvider(
        "a", [providers.ProviderError("503", retryable=True, status=503)] * 4
    )
    config = make_config(chain(("a", "m", "fam")), max_attempts=4)
    config["retry"].update(
        {"busy_delays_seconds": [10, 30], "jitter_ratio": 0, "total_time_budget_seconds": 45}
    )
    sleeps = []
    with pytest.raises(providers.SkipRun):
        providers.generate(
            "writer", "p", config=config, providers={"a": provider}, env=keyed("a"),
            sleep=sleeps.append,
        )
    assert sleeps == [10, 30]  # 40s of the 45s budget; the next 30s wait would exceed it
    assert len(provider.calls) == 3


def test_invalid_json_falls_back_to_next_provider():
    first = FakeProvider("a", ["this is not json"])
    second = FakeProvider("b", ['{"ok": true}'])
    result = providers.generate(
        "writer", "p", {"type": "object"},
        config=make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb"))),
        providers={"a": first, "b": second}, env=keyed("a", "b"),
        sleep=lambda _delay: None,
    )
    assert result.value == {"ok": True}


def test_missing_api_key_skips_provider():
    first = FakeProvider("a", ["never"], env_key="A_MISSING")
    second = FakeProvider("b", ["from-b"])
    result = providers.generate(
        "writer", "p", config=make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb"))),
        providers={"a": first, "b": second}, env=keyed("b"),
    )
    assert result.value == "from-b"
    assert first.calls == []


def test_unknown_provider_is_skipped():
    second = FakeProvider("b", ["from-b"])
    result = providers.generate(
        "writer", "p", config=make_config(chain(("ghost", "m1", "x"), ("b", "m2", "fb"))),
        providers={"b": second}, env=keyed("b"),
    )
    assert result.value == "from-b"


def test_all_providers_fail_raises_skiprun():
    first = FakeProvider("a", [providers.ProviderError("down", retryable=True)])
    second = FakeProvider("b", [providers.ProviderError("down", retryable=False)])
    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "writer", "p", config=make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb")), max_attempts=1),
            providers={"a": first, "b": second}, env=keyed("a", "b"),
            sleep=lambda _delay: None,
        )
    assert "role 'writer'" in str(excinfo.value)


def test_unknown_role_raises_value_error():
    with pytest.raises(ValueError, match="unknown role"):
        providers.generate("narrator", "p", config=make_config([]))


# --- writer/verifier family guard (PLAN.md principle 4) ----------------------


def test_verifier_uses_non_writer_family_after_writer_fallback():
    writer_chain = chain(("gemini", "g-model", "google"), ("mistral", "m-model", "mistral"))
    verifier_chain = chain(("mistral", "m-model", "mistral"), ("gemini", "g-model", "google"))
    config = {
        "roles": {"writer": writer_chain, "verifier": verifier_chain},
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", [providers.ProviderError("down", retryable=False)])
    mistral = FakeProvider("mistral", ["written"])
    run = providers.RunState()

    writer = providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )
    assert writer.family == "mistral"
    assert run.writer_family == "mistral"

    verifier = providers.generate(
        "verifier", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )
    assert verifier.provider == "gemini"
    assert verifier.family == "google"
    assert verifier.family != writer.family
    assert len(mistral.calls) == 1  # mistral served the writer only, skipped for verifier


def test_verifier_skiprun_when_every_verifier_shares_writer_family():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google"), ("mistral", "m", "mistral")),
            "verifier": chain(("mistral", "m", "mistral"), ("mistral", "m2", "mistral")),
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", [providers.ProviderError("down", retryable=False)])
    mistral = FakeProvider("mistral", ["written", "verified"])
    run = providers.RunState()

    providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )
    assert run.writer_family == "mistral"

    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "verifier", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
            env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
        )
    message = str(excinfo.value)
    assert "different model families" in message
    assert "mistral" in message


def test_verifier_normal_case_uses_different_family():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google")),
            "verifier": chain(("mistral", "m", "mistral"), ("gemini", "g", "google")),
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", ["written", "verified"])
    mistral = FakeProvider("mistral", ["verified"])
    run = providers.RunState()

    writer = providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run,
    )
    verifier = providers.generate(
        "verifier", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run,
    )
    assert writer.family == "google"
    assert verifier.family == "mistral"
    assert writer.family != verifier.family


# --- repair pass changes the writer family -----------------------------------
# The repair is a second writer call. If it falls back to a different family,
# RunState must report that family, the verifier must be kept off it, and when
# no other-family verifier exists the run must skip (never MissingWriterFamily).


def repair_family_config(verifier_chain):
    return {
        "roles": {
            "writer": chain(("gemini", "g", "google"), ("groq", "o", "openai")),
            "verifier": verifier_chain,
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }


def test_repair_family_change_updates_state_and_forces_verifier_off_it():
    config = repair_family_config(chain(("groq", "o", "openai"), ("mistral", "m", "mistral")))
    # Original writer served by google; the repair's google call fails, so it
    # falls back to groq (openai) and produces the repaired text.
    gemini = FakeProvider("gemini", ["original draft", providers.ProviderError("down", retryable=False)])
    groq = FakeProvider("groq", ["repaired draft"])
    mistral = FakeProvider("mistral", ["verdict"])
    pool = {"gemini": gemini, "groq": groq, "mistral": mistral}
    env = keyed("gemini", "groq", "mistral")
    run = providers.RunState()

    original = providers.generate(
        "writer", "p", config=config, providers=pool, env=env, run_state=run, sleep=lambda _d: None,
    )
    repaired = providers.generate(
        "writer", "p", config=config, providers=pool, env=env, run_state=run, sleep=lambda _d: None,
    )

    # (1) the repair's family is the one recorded, and both are remembered.
    assert original.family == "google"
    assert repaired.family == "openai"
    assert run.writer_family == "openai"
    assert run.writer_families == ["google", "openai"]

    verifier = providers.generate(
        "verifier", "p", config=config, providers=pool, env=env, run_state=run, sleep=lambda _d: None,
    )
    # (2) the verifier avoids the repaired text's family, not the original's.
    assert verifier.family == "mistral"
    assert verifier.family != repaired.family
    assert len(groq.calls) == 1  # groq wrote the repair only; skipped for the verifier
    assert len(mistral.calls) == 1


def test_repair_family_change_skips_when_only_the_new_family_verifies():
    config = repair_family_config(chain(("groq", "o", "openai")))
    gemini = FakeProvider("gemini", ["original draft", providers.ProviderError("down", retryable=False)])
    groq = FakeProvider("groq", ["repaired draft"])
    pool = {"gemini": gemini, "groq": groq}
    env = keyed("gemini", "groq")
    run = providers.RunState()

    providers.generate("writer", "p", config=config, providers=pool, env=env, run_state=run, sleep=lambda _d: None)
    providers.generate("writer", "p", config=config, providers=pool, env=env, run_state=run, sleep=lambda _d: None)
    assert run.writer_family == "openai"

    # (3) with only the repaired text's family available the run must skip, and
    # the failure must be a skip (publish nothing), not a missing-family bug.
    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate("verifier", "p", config=config, providers=pool, env=env, run_state=run, sleep=lambda _d: None)
    assert not isinstance(excinfo.value, providers.MissingWriterFamilyError)
    assert "different model families" in str(excinfo.value)
    assert len(groq.calls) == 1  # the verifier never called the repair's family



# These mirror the configure chains: gemini(google) + groq(openai) + mistral.
# Every writer family must leave the verifier a different-family model.


def test_pairing_gemini_writer_with_groq_verifier():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google"), ("groq", "x", "openai"), ("mistral", "m", "mistral")),
            "verifier": chain(("groq", "x", "openai"), ("gemini", "g", "google"), ("mistral", "m", "mistral")),
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", ["written", "never"])
    groq = FakeProvider("groq", ["verified"])
    mistral = FakeProvider("mistral", ["never"])
    run = providers.RunState()

    writer = providers.generate(
        "writer", "p", config=config,
        providers={"gemini": gemini, "groq": groq, "mistral": mistral},
        env=keyed("gemini", "groq", "mistral"), run_state=run,
    )
    verifier = providers.generate(
        "verifier", "p", config=config,
        providers={"gemini": gemini, "groq": groq, "mistral": mistral},
        env=keyed("gemini", "groq", "mistral"), run_state=run,
    )
    assert writer.family == "google"
    assert verifier.provider == "groq"
    assert verifier.family == "openai"
    assert verifier.family != writer.family
    assert len(gemini.calls) == 1  # gemini writer only; excluded from the verifier


def test_pairing_groq_writer_with_gemini_verifier():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google"), ("groq", "x", "openai"), ("mistral", "m", "mistral")),
            "verifier": chain(("groq", "x", "openai"), ("gemini", "g", "google"), ("mistral", "m", "mistral")),
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", [providers.ProviderError("down", retryable=False), "verified"])
    groq = FakeProvider("groq", ["written", "never"])
    mistral = FakeProvider("mistral", ["never"])
    run = providers.RunState()

    writer = providers.generate(
        "writer", "p", config=config,
        providers={"gemini": gemini, "groq": groq, "mistral": mistral},
        env=keyed("gemini", "groq", "mistral"), run_state=run,
    )
    verifier = providers.generate(
        "verifier", "p", config=config,
        providers={"gemini": gemini, "groq": groq, "mistral": mistral},
        env=keyed("gemini", "groq", "mistral"), run_state=run,
    )
    assert writer.provider == "groq"
    assert writer.family == "openai"
    assert verifier.provider == "gemini"
    assert verifier.family == "google"
    assert verifier.family != writer.family
    assert len(groq.calls) == 1  # groq writer only; excluded from the verifier


def test_pairing_mistral_writer_with_groq_verifier():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google"), ("groq", "x", "openai"), ("mistral", "m", "mistral")),
            "verifier": chain(("groq", "x", "openai"), ("gemini", "g", "google"), ("mistral", "m", "mistral")),
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", [providers.ProviderError("down", retryable=False), "never"])
    groq = FakeProvider("groq", [providers.ProviderError("down", retryable=False), "verified"])
    mistral = FakeProvider("mistral", ["written", "never"])
    run = providers.RunState()

    writer = providers.generate(
        "writer", "p", config=config,
        providers={"gemini": gemini, "groq": groq, "mistral": mistral},
        env=keyed("gemini", "groq", "mistral"), run_state=run,
    )
    verifier = providers.generate(
        "verifier", "p", config=config,
        providers={"gemini": gemini, "groq": groq, "mistral": mistral},
        env=keyed("gemini", "groq", "mistral"), run_state=run,
    )
    assert writer.provider == "mistral"
    assert writer.family == "mistral"
    assert verifier.provider == "groq"
    assert verifier.family == "openai"
    assert verifier.family != writer.family


def test_shipped_config_guard_holds_for_every_writer_family():
    def enabled(entries):
        return [entry for entry in entries if entry.get("enabled", True)]

    config = providers.load_config()
    writer_families = {entry["family"] for entry in enabled(config["roles"]["writer"])}
    verifier = enabled(config["roles"]["verifier"])
    for family in writer_families:
        remaining = [entry for entry in verifier if entry["family"] != family]
        assert remaining, f"verifier has no eligible model when writer family is {family}"
        assert any(entry.get("enabled", True) for entry in remaining)


def _writer_gemini_entries(config):
    return [
        entry for entry in config["roles"]["writer"]
        if entry["provider"] == "gemini" and entry.get("enabled", True)
    ]


def test_writer_503_falls_to_second_gemini_model_keeping_family_google():
    config = providers.load_config()
    config["retry"] = {**config["retry"], "max_attempts": 1}  # no wait: fall through per model
    gemini_entries = _writer_gemini_entries(config)
    assert len(gemini_entries) >= 2, "writer needs a second Gemini model as a same-provider fallback"
    primary, backup = gemini_entries[0]["model"], gemini_entries[1]["model"]
    assert primary != backup

    anthropic = FakeProvider("anthropic", [providers.ProviderError("529", retryable=True, status=529)])
    gemini = FakeProvider(
        "gemini",
        [providers.ProviderError("503", retryable=True, status=503), "draft-from-backup"],
    )

    result = providers.generate(
        "writer", "p", config=config,
        providers={"anthropic": anthropic, "gemini": gemini}, env=keyed("anthropic", "gemini"),
        sleep=lambda _d: None,
    )
    assert result.provider == "gemini"
    assert result.family == "google"  # the backup is the same family, so the guard still excludes Google
    assert result.model == backup
    assert [call["model"] for call in gemini.calls] == [primary, backup]
    assert len(result.fallbacks) == 2 and primary in result.fallbacks[1]


def test_haiku_is_the_writer_and_gemini_only_its_backup():
    # Owner decision, 2026-11-29: Haiku writes; Gemini writes only when Anthropic fails.
    config = providers.load_config()
    writers = [entry for entry in config["roles"]["writer"] if entry.get("enabled", True)]
    assert (writers[0]["provider"], writers[0]["model"], writers[0]["family"]) == ("anthropic", "claude-haiku-5-5", "anthropic")
    assert all(entry["provider"] == "gemini" for entry in writers[1:])
    anthropic = FakeProvider("anthropic", ["draft-from-haiku"])
    gemini = FakeProvider("gemini", ["never"])
    result = providers.generate(
        "writer", "p", config=config,
        providers={"anthropic": anthropic, "gemini": gemini}, env=keyed("anthropic", "gemini"),
        sleep=lambda _d: None,
    )
    assert (result.provider, result.family, result.value) == ("anthropic", "anthropic", "draft-from-haiku")
    assert gemini.calls == []


def test_gpt_oss_never_writes_even_when_every_other_writer_fails():
    # All 5 archived gpt-oss articles failed (commentary, leaked fact lines); it stays a verifier only.
    config = providers.load_config()
    config["retry"] = {**config["retry"], "max_attempts": 1}
    failure = providers.ProviderError("503", retryable=True, status=503)
    anthropic = FakeProvider("anthropic", [failure])
    gemini = FakeProvider("gemini", [failure] * len(_writer_gemini_entries(config)))
    groq = FakeProvider("groq", ["draft-from-groq"])
    with pytest.raises(providers.SkipRun):
        providers.generate(
            "writer", "p", config=config,
            providers={"anthropic": anthropic, "gemini": gemini, "groq": groq},
            env=keyed("anthropic", "gemini", "groq"), sleep=lambda _d: None,
        )
    assert groq.calls == []
    assert any(entry["model"] == "openai/gpt-oss-120b" for entry in config["roles"]["verifier"])


def test_disabled_entries_are_never_called():
    config = {
        "roles": {"writer": chain(("gemini", "g", "google"), ("mistral", "m", "mistral"))},
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    config["roles"]["writer"][1]["enabled"] = False
    gemini = FakeProvider("gemini", ["ok"])
    mistral = FakeProvider("mistral", ["never"])

    result = providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), dry_run=False,
    )
    assert result.provider == "gemini"
    assert result.model == "g"
    assert mistral.calls == []


def test_all_disabled_role_raises_skiprun():
    config = make_config(chain(("gemini", "g", "google")))
    config["roles"]["writer"][0]["enabled"] = False
    with pytest.raises(providers.SkipRun, match="disabled"):
        providers.generate(
            "writer", "p", config=config, providers={"gemini": FakeProvider("gemini", ["x"])},
            env=keyed("gemini"), dry_run=False,
        )


def test_verifier_without_writer_family_raises_and_skips_provider():
    config = make_config(chain(("mistral", "m", "mistral")), role="verifier")
    mistral = FakeProvider("mistral", ["never"])
    with pytest.raises(providers.MissingWriterFamilyError):
        providers.generate(
            "verifier", "p", config=config, providers={"mistral": mistral}, env=keyed("mistral"),
        )
    assert mistral.calls == []


def test_verifier_with_empty_run_state_raises():
    config = make_config(chain(("mistral", "m", "mistral")), role="verifier")
    run = providers.RunState()
    mistral = FakeProvider("mistral", ["never"])
    with pytest.raises(providers.MissingWriterFamilyError):
        providers.generate(
            "verifier", "p", config=config, providers={"mistral": mistral},
            env=keyed("mistral"), run_state=run,
        )
    assert mistral.calls == []


def test_verifier_dry_run_without_state_is_allowed():
    config = make_config(chain(("mistral", "m", "mistral")), role="verifier")
    result = providers.generate("verifier", "p", config=config, dry_run=True)
    assert result.provider == "mock"
    assert result.family == "mistral"


def test_verifier_all_mock_chain_without_state_is_allowed():
    config = make_config(chain(("mock", "m", "mistral")), role="verifier")
    result = providers.generate(
        "verifier", "p", config=config, providers={"mock": providers.MockProvider()},
        env={}, dry_run=False,
    )
    assert result.provider == "mock"
    assert result.family == "mistral"


def test_explicit_exclude_families_filters_any_role():
    config = make_config(chain(("gemini", "g", "google"), ("mistral", "m", "mistral")))
    gemini = FakeProvider("gemini", ["never"])
    mistral = FakeProvider("mistral", ["ok"])
    result = providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), exclude_families={"google"},
    )
    assert result.provider == "mistral"
    assert gemini.calls == []


def test_explicit_exclude_families_skiprun_when_empty():
    config = make_config(chain(("gemini", "g", "google")))
    with pytest.raises(providers.SkipRun, match="different"):
        providers.generate(
            "writer", "p", config=config, providers={"gemini": FakeProvider("gemini")},
            env=keyed("gemini"), exclude_families={"google"},
        )


def test_run_report_lists_families_and_fallbacks():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google"), ("mistral", "m", "mistral")),
            "verifier": chain(("mistral", "m", "mistral"), ("gemini", "g", "google")),
        },
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", [providers.ProviderError("down", retryable=False), "verified"])
    mistral = FakeProvider("mistral", ["written"])
    run = providers.RunState()

    providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )
    providers.generate(
        "verifier", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )

    report = run.report()
    assert report["writer_family"] == "mistral"
    assert report["verifier_family"] == "google"
    assert report["writer"]["provider"] == "mistral"
    assert report["verifier"]["provider"] == "gemini"
    assert any("google" in entry for entry in report["fallbacks"])


def test_generate_logs_chosen_family(caplog):
    provider = FakeProvider("a", ["text"])
    with caplog.at_level(logging.INFO, logger="gamersxpress.pipeline"):
        providers.generate(
            "writer", "p", config=make_config(chain(("a", "m", "fam"))),
            providers={"a": provider}, env=keyed("a"),
        )
    assert any("family=fam" in record.getMessage() for record in caplog.records)


# --- provider wire formats ---------------------------------------------------


def test_gemini_payload_and_extract():
    provider = providers.GeminiProvider()
    schema = {
        "type": "object",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
        "additionalProperties": False,
    }
    url, payload, headers = provider.prepare("gemini-x", "hi", "KEY", schema)
    assert url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-x:generateContent"
    assert headers["x-goog-api-key"] == "KEY"
    assert payload["contents"][0]["parts"][0]["text"] == "hi"
    generation = payload["generationConfig"]
    assert generation["responseMimeType"] == "application/json"
    assert generation["responseSchema"]["type"] == "OBJECT"
    assert generation["responseSchema"]["properties"]["a"]["type"] == "STRING"
    assert "additionalProperties" not in generation["responseSchema"]

    data = {"candidates": [{"content": {"parts": [{"text": "hello"}]}}]}
    completion = provider.extract(data)
    assert completion.text == "hello"
    assert completion.finish_reason is None


def test_gemini_extract_handles_blocked_response():
    provider = providers.GeminiProvider()
    with pytest.raises(providers.ProviderError) as excinfo:
        provider.extract({"promptFeedback": {"blockReason": "SAFETY"}})
    assert excinfo.value.retryable is False


def test_mistral_payload_and_extract():
    provider = providers.MistralProvider()
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    url, payload, headers = provider.prepare("mistral-x", "hi", "KEY", schema)
    assert url == "https://api.mistral.ai/v1/chat/completions"
    assert headers["Authorization"] == "Bearer KEY"
    assert payload["messages"] == [{"role": "user", "content": "hi"}]
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["schema"] == schema
    assert payload["response_format"]["json_schema"]["strict"] is True

    data = {"choices": [{"message": {"content": "hello"}}]}
    assert provider.extract(data).text == "hello"


def test_groq_is_registered_with_groq_key():
    provider = providers.default_providers()["groq"]
    assert isinstance(provider, providers.GroqProvider)
    assert provider.env_key == "GROQ_API_KEY"
    assert provider.base_url == "https://api.groq.com/openai/v1"


def test_groq_payload_and_extract():
    provider = providers.GroqProvider()
    url, payload, headers = provider.prepare("openai/gpt-oss-20b", "hi", "KEY", None)
    assert url == "https://api.groq.com/openai/v1/chat/completions"
    assert headers["Authorization"] == "Bearer KEY"
    assert payload["model"] == "openai/gpt-oss-20b"
    assert payload["messages"] == [{"role": "user", "content": "hi"}]

    data = {"choices": [{"message": {"content": "hello"}}]}
    assert provider.extract(data).text == "hello"


def test_groq_extract_reports_finish_reason_and_usage():
    provider = providers.GroqProvider()
    completion = provider.extract(
        {
            "choices": [{"message": {"content": "grow"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
    )
    assert completion.text == "grow"
    assert completion.finish_reason == "length"
    assert completion.usage["completion_tokens"] == 5


def test_groq_empty_content_is_a_provider_error():
    provider = providers.GroqProvider()
    with pytest.raises(providers.ProviderError, match="empty content"):
        provider.extract({"choices": [{"message": {"content": None}}]})


def test_http_post_json_sends_identifying_user_agent(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return b'{"ok": true}'

    def fake_urlopen(request, timeout):
        captured["ua"] = request.get_header("User-agent")
        captured["url"] = request.full_url
        return FakeResponse()

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    result = providers.http_post_json(
        "https://api.groq.com/openai/v1/chat/completions", {"a": 1}, {"Content-Type": "application/json"}
    )
    assert result == {"ok": True}
    assert captured["url"].startswith("https://api.groq.com/openai/v1/chat/completions")
    assert captured["ua"] == "GamersXpress/0.1 (+https://gamersxpress.com)"


def test_complete_uses_injected_transport():
    provider = providers.GeminiProvider()
    captured = {}

    def transport(url, payload, headers):
        captured["url"] = url
        return {"candidates": [{"content": {"parts": [{"text": "x"}]}}]}

    assert provider.complete("m", "p", api_key="k", transport=transport).text == "x"
    assert captured["url"].endswith(":generateContent")


@pytest.mark.parametrize(
    "status,expected",
    [(429, True), (500, True), (503, True), (408, False), (400, False), (404, False)],
)
def test_retryable_status_classification(status, expected):
    assert providers._is_retryable_status(status) is expected


# --- per-model provider options and finish_reason="length" --------------------


def test_groq_options_land_in_payload():
    provider = providers.GroqProvider()
    url, payload, headers = provider.prepare(
        "openai/gpt-oss-120b", "hi", "KEY", None,
        options={"max_completion_tokens": 8192, "reasoning_effort": "low", "response_format": "json_object"},
    )
    assert payload["max_completion_tokens"] == 8192
    assert payload["reasoning_effort"] == "low"
    assert payload["response_format"] == {"type": "json_object"}


def test_json_schema_takes_precedence_over_response_format_option():
    provider = providers.GroqProvider()
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    _url, payload, _headers = provider.prepare(
        "openai/gpt-oss-120b", "hi", "KEY", schema, options={"response_format": "json_object"}
    )
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["schema"] == schema


def test_gemini_response_mime_type_option():
    provider = providers.GeminiProvider()
    _url, payload, _headers = provider.prepare(
        "gemini-x", "hi", "KEY", None, options={"response_mime_type": "application/json"}
    )
    assert payload["generationConfig"]["responseMimeType"] == "application/json"


def test_gemini_max_output_tokens_option():
    provider = providers.GeminiProvider()
    _url, payload, _headers = provider.prepare(
        "gemini-x", "hi", "KEY", None, options={"max_output_tokens": 4096}
    )
    assert payload["generationConfig"]["maxOutputTokens"] == 4096


def test_undocumented_options_are_not_sent(caplog):
    provider = providers.GroqProvider()
    _url, payload, _headers = provider.prepare(
        "openai/gpt-oss-120b", "hi", "KEY", None, options={"temperature": 2.0, "max_completion_tokens": 100}
    )
    assert "temperature" not in payload
    assert payload["max_completion_tokens"] == 100
    assert any("temperature" in record.getMessage() for record in caplog.records)


def test_generate_passes_entry_options_to_provider():
    options = {"max_completion_tokens": 8192, "reasoning_effort": "low"}
    provider = FakeProvider("a", ["text"])
    result = providers.generate(
        "writer", "p", config=make_config([{"provider": "a", "model": "m", "family": "fam", "options": options}]),
        providers={"a": provider}, env=keyed("a"),
    )
    assert result.value == "text"
    assert provider.calls[0]["options"] == options


def test_generation_reports_finish_reason_and_usage():
    provider = FakeProvider(
        "a", [providers.Completion(text="hey", finish_reason="stop", usage={"a": 1}, raw={"choices": []})]
    )
    result = providers.generate(
        "writer", "p", config=make_config(chain(("a", "m", "fam"))),
        providers={"a": provider}, env=keyed("a"),
    )
    assert result.value == "hey"
    assert result.finish_reason == "stop"
    assert result.usage == {"a": 1}
    assert result.raw == {"choices": []}


def test_length_truncation_retries_with_larger_budget_once():
    options = {"max_completion_tokens": 8192}
    provider = FakeProvider(
        "a",
        [
            providers.Completion(text='{"partial', finish_reason="length"),
            providers.Completion(text="full", finish_reason="stop"),
        ],
    )
    config = make_config([{"provider": "a", "model": "m", "family": "fam", "options": options}])
    config["retry"].update(
        {"length_retries": 1, "length_budget_multiplier": 2, "length_budget_cap": 20000}
    )
    result = providers.generate("writer", "p", config=config, providers={"a": provider}, env=keyed("a"))
    assert result.value == "full"
    assert result.finish_reason == "stop"
    assert provider.calls[0]["options"]["max_completion_tokens"] == 8192
    assert provider.calls[1]["options"]["max_completion_tokens"] == 16384


def test_length_truncation_budget_is_clamped_to_cap():
    options = {"max_completion_tokens": 8192}
    provider = FakeProvider(
        "a",
        [
            providers.Completion(text="trunc", finish_reason="length"),
            providers.Completion(text="full", finish_reason="stop"),
        ],
    )
    config = make_config([{"provider": "a", "model": "m", "family": "fam", "options": options}])
    config["retry"].update(
        {"length_retries": 1, "length_budget_multiplier": 2, "length_budget_cap": 9000}
    )
    result = providers.generate("writer", "p", config=config, providers={"a": provider}, env=keyed("a"))
    assert result.value == "full"
    assert provider.calls[1]["options"]["max_completion_tokens"] == 9000  # 16384 clamped to 9000


def test_length_truncation_stops_when_cap_cannot_grow_budget():
    options = {"max_completion_tokens": 8192}
    provider = FakeProvider("a", [providers.Completion(text="trunc", finish_reason="length")])
    config = make_config([{"provider": "a", "model": "m", "family": "fam", "options": options}])
    config["retry"].update(
        {"length_retries": 1, "length_budget_multiplier": 2, "length_budget_cap": 8192}
    )
    result = providers.generate("writer", "p", config=config, providers={"a": provider}, env=keyed("a"))
    assert result.value == "trunc"
    assert result.finish_reason == "length"
    assert len(provider.calls) == 1  # cap does not exceed the current budget, so no retry


def test_length_truncation_after_retries_skips_when_the_only_verifier_truncates():
    options = {"max_completion_tokens": 8192}
    provider = FakeProvider(
        "a",
        [
            providers.Completion(text="v1-trunc", finish_reason="length"),
            providers.Completion(text="v2-trunc", finish_reason="length"),
        ],
    )
    config = make_config([{"provider": "a", "model": "m", "family": "fam", "options": options}], role="verifier")
    config["retry"].update(
        {"length_retries": 1, "length_budget_multiplier": 2, "length_budget_cap": 20000}
    )
    with pytest.raises(providers.SkipRun) as raised:
        providers.generate(
            "verifier", "p", config=config, providers={"a": provider}, env=keyed("a"),
            run_state=_run_with_writer_family("google"),
        )
    # A truncated verdict is never returned or parsed: it is no verdict at all.
    assert raised.value.role == "verifier"
    assert "finish_reason=length" in str(raised.value)
    assert len(provider.calls) == 2  # the one larger-budget retry still happens first


def test_length_truncation_with_json_schema_falls_back():
    first = FakeProvider("a", [providers.Completion(text="nope", finish_reason="length")])
    second = FakeProvider("b", ['{"ok": true}'])
    config = {
        "roles": {"writer": chain(("a", "m1", "fa"), ("b", "m2", "fb"))},
        "retry": {
            "max_attempts": 1,
            "base_delay_seconds": 1,
            "max_delay_seconds": 30,
            "length_retries": 1,
            "length_budget_multiplier": 2,
            "length_budget_cap": 20000,
        },
    }
    result = providers.generate(
        "writer", "p", {"type": "object"}, config=config,
        providers={"a": first, "b": second}, env=keyed("a", "b"),
        sleep=lambda _delay: None,
    )
    # No budget key was set, so no length retry happened; the truncated output
    # never reached the JSON parser, and the next provider served instead.
    assert result.value == {"ok": True}
    assert len(first.calls) == 1


def _run_with_writer_family(family):
    run = providers.RunState()
    run.record(providers.Generation("writer", "stub", "s", family, "DRAFT"))
    return run


# --- config and env ----------------------------------------------------------


def test_load_config_reads_roles(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "roles:\n  fast:\n    - provider: gemini\n      model: m\n      family: google\n"
        "retry:\n  max_attempts: 5\n",
        encoding="utf-8",
    )
    config = providers.load_config(path)
    assert config["roles"]["fast"] == [{"provider": "gemini", "model": "m", "family": "google"}]
    assert config["retry"]["max_attempts"] == 5


def test_load_config_rejects_missing_roles(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("retry:\n  max_attempts: 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="roles"):
        providers.load_config(path)


def test_load_config_rejects_missing_family(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "roles:\n  fast:\n    - provider: gemini\n      model: m\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="family"):
        providers.load_config(path)


def _roles_yaml(provider, model, family="fam"):
    return (
        f"roles:\n  fast:\n    - provider: {provider}\n      model: {model}\n"
        f"      family: {family}\n"
    )


def test_load_config_cache_refreshes_after_file_changes(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_roles_yaml("gemini", "model-one"), encoding="utf-8")
    assert providers.load_config(path)["roles"]["fast"][0]["model"] == "model-one"
    # A second read of the unchanged file is served from cache.
    assert providers.load_config(path)["roles"]["fast"][0]["model"] == "model-one"
    path.write_text(_roles_yaml("gemini", "model-two-changed"), encoding="utf-8")
    assert providers.load_config(path)["roles"]["fast"][0]["model"] == "model-two-changed"


def test_load_config_cache_refreshes_on_same_size_edit(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_roles_yaml("gemini", "aaa"), encoding="utf-8")
    assert providers.load_config(path)["roles"]["fast"][0]["model"] == "aaa"
    # Same byte length, so only mtime_ns changes; force a distinct timestamp.
    path.write_text(_roles_yaml("gemini", "bbb"), encoding="utf-8")
    os.utime(path, ns=(time.time_ns(), time.time_ns() + 1_000_000_000))
    assert providers.load_config(path)["roles"]["fast"][0]["model"] == "bbb"


def test_load_config_returns_an_independent_copy(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_roles_yaml("gemini", "m"), encoding="utf-8")
    first = providers.load_config(path)
    first["roles"]["fast"][0]["model"] = "poisoned"
    first["injected"] = True
    second = providers.load_config(path)
    assert second["roles"]["fast"][0]["model"] == "m"
    assert "injected" not in second


def test_load_config_cache_never_collides_across_paths(tmp_path):
    first = tmp_path / "first.yaml"
    second = tmp_path / "second.yaml"
    first.write_text(_roles_yaml("gemini", "model-a"), encoding="utf-8")
    second.write_text(_roles_yaml("mistral", "model-b"), encoding="utf-8")
    assert providers.load_config(first)["roles"]["fast"][0]["provider"] == "gemini"
    assert providers.load_config(second)["roles"]["fast"][0]["provider"] == "mistral"


def test_clear_config_cache_drops_a_cached_entry(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_roles_yaml("gemini", "m"), encoding="utf-8")
    providers.load_config(path)
    providers.clear_config_cache()
    assert providers._CONFIG_CACHE == {}


def test_load_env_reads_file_without_overriding_existing(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "# comment\nGEMINI_API_KEY=file-key\nMISTRAL_API_KEY=\"quoted\"\nBAD LINE\n",
        encoding="utf-8",
    )
    env = providers.load_env(path, base={"GEMINI_API_KEY": "real-key"})
    assert env["GEMINI_API_KEY"] == "real-key"
    assert env["MISTRAL_API_KEY"] == "quoted"
    assert "BAD LINE" not in env


def test_shipped_config_has_all_roles_and_families():
    config = providers.load_config()
    for role in providers.VALID_ROLES:
        assert config["roles"].get(role), f"missing role {role}"
    for entries in config["roles"].values():
        for entry in entries:
            assert entry["provider"] and entry["model"] and entry["family"]


# --- wall-clock call and role deadlines ---------------------------------------


def test_a_call_past_max_call_seconds_is_abandoned_without_touching_shared_state():
    class SlowProvider(providers.Provider):
        name = "slow"
        env_key = "SLOW_KEY"

        def __init__(self):
            self.finished = False

        def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
            time.sleep(0.4)
            self.finished = True
            return providers.Completion(text="late", finish_reason="stop")

    slow = SlowProvider()
    config = make_config(chain(("slow", "m", "fam")))
    config["provider"] = {"max_call_seconds": {"writer": 0.05}}
    run = providers.RunState()

    started = time.monotonic()
    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "writer", "p", config=config, providers={"slow": slow}, env=keyed("slow"),
            run_state=run, sleep=lambda _d: None,
        )
    elapsed = time.monotonic() - started

    # Abandoned in about max_call_seconds, not after the worker's 0.4s sleep.
    assert elapsed < 0.35
    assert "abandoned" in str(excinfo.value)
    # Let the abandoned worker finish; its late return value cannot reach the
    # pipeline's shared state (only the caller records a generation).
    deadline = time.monotonic() + 2.0
    while not slow.finished and time.monotonic() < deadline:
        time.sleep(0.02)
    assert slow.finished is True
    assert run.calls == 0
    assert run.generations == {}
    assert run.writers == []


def test_role_deadline_stops_further_attempts_and_raises_skiprun(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr(providers.time, "monotonic", lambda: clock["now"])

    class TickingProvider(providers.Provider):
        name = "a"
        env_key = "A_KEY"

        def __init__(self):
            self.calls = []

        def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
            self.calls.append(model)
            clock["now"] += 11.0  # this attempt consumes the entire role budget
            raise providers.ProviderError("boom", retryable=False)

    first = TickingProvider()
    second = FakeProvider("b", ["never"])
    config = make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb")))
    config["provider"] = {"max_role_seconds": {"writer": 10}}

    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "writer", "p", config=config, providers={"a": first, "b": second},
            env=keyed("a", "b"), sleep=lambda _d: None,
        )

    assert first.calls == ["m1"]
    assert second.calls == [], "a provider past the role deadline must never be called"
    assert "max_role_seconds" in str(excinfo.value)


# --- prompt sizing against a provider's TPM limit -----------------------------


def test_a_4300_token_prompt_on_an_8000_limit_is_capped_near_2900():
    prompt = "x" * 15050  # ~4300 tokens at 3.5 chars/token
    sized, cap = providers._sized_options_for_openai(
        "groq", "openai/gpt-oss-120b", prompt, None, "writer",
        {"groq": {"openai/gpt-oss-120b": 8000}}, {"writer": 1500},
    )
    assert 2850 <= cap <= 2950  # 0.9*8000 - 4300 = 2900
    assert sized["max_completion_tokens"] == cap


def test_a_prompt_leaving_less_than_min_output_is_skipped_without_a_request():
    provider = FakeOpenAIProvider("groq")
    config = make_config([{"provider": "groq", "model": "openai/gpt-oss-120b", "family": "openai"}])
    # ~6000 tokens: 0.9*8000 - 6000 = 1200, below the writer's 1500 minimum.
    prompt = "x" * 21000

    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "writer", prompt, config=config, providers={"groq": provider}, env=keyed("groq"),
        )

    assert provider.calls == [], "no request may be issued when the prompt is too large"
    assert "prompt too large for provider rate limit" in str(excinfo.value)


def test_a_too_large_prompt_retries_the_same_provider_with_the_fallback_prompt():
    provider = FakeOpenAIProvider("groq")
    config = make_config([{"provider": "groq", "model": "openai/gpt-oss-120b", "family": "openai"}])
    primary = "x" * 21000  # ~6000 tokens: below the writer minimum
    fallback = "y" * 14000  # ~4000 tokens: leaves a 3200 cap

    result = providers.generate(
        "writer", primary, config=config, providers={"groq": provider}, env=keyed("groq"),
        fallback_prompt=fallback,
    )

    assert result.provider == "groq"
    assert len(provider.calls) == 1, "the same entry is retried, not skipped"
    assert provider.calls[0]["prompt"] == fallback


def test_a_fallback_prompt_never_replaces_a_primary_prompt_that_fits():
    provider = FakeOpenAIProvider("groq")
    config = make_config([{"provider": "groq", "model": "openai/gpt-oss-120b", "family": "openai"}])

    providers.generate(
        "writer", "primary prompt", config=config, providers={"groq": provider},
        env=keyed("groq"), fallback_prompt="fallback",
    )

    assert provider.calls[0]["prompt"] == "primary prompt"


def test_the_fallback_prompt_is_only_tried_on_the_entry_that_needs_it():
    groq = FakeOpenAIProvider("groq")
    other = FakeOpenAIProvider("b")
    config = make_config(
        chain(("groq", "openai/gpt-oss-120b", "openai"), ("b", "m2", "fb"))
    )

    result = providers.generate(
        "writer", "x" * 21000, config=config, providers={"groq": groq, "b": other},
        env=keyed("groq", "b"), fallback_prompt="y" * 14000,
    )

    assert result.provider == "groq"
    assert groq.calls[0]["prompt"] == "y" * 14000
    assert other.calls == []


def test_a_fallback_prompt_that_is_still_too_large_skips_the_entry():
    provider = FakeOpenAIProvider("groq")
    config = make_config([{"provider": "groq", "model": "openai/gpt-oss-120b", "family": "openai"}])

    with pytest.raises(providers.SkipRun):
        providers.generate(
            "writer", "x" * 21000, config=config, providers={"groq": provider},
            env=keyed("groq"), fallback_prompt="y" * 21000,
        )

    assert provider.calls == []


def test_a_413_shrinks_the_cap_and_retries_once():
    too_large = providers.ProviderError(
        "HTTP 413 from groq: Request too large ... Limit 3000 TPM",
        retryable=False, status=413,
    )
    provider = FakeOpenAIProvider("groq", [too_large, "ok"])
    config = make_config(
        [{"provider": "groq", "model": "openai/gpt-oss-120b", "family": "openai"}], max_attempts=1
    )

    result = providers.generate(
        "writer", "p", config=config, providers={"groq": provider}, env=keyed("groq"),
    )

    assert result.value == "ok"
    assert len(provider.calls) == 2, "exactly one shrink-and-retry"
    first_cap = provider.calls[0]["options"]["max_completion_tokens"]
    second_cap = provider.calls[1]["options"]["max_completion_tokens"]
    assert second_cap < first_cap
    # The cap is rebuilt from the (lower) limit named in the 413 body.
    assert second_cap == int(3000 - len("p") / 3.5)


def test_a_second_413_moves_to_the_next_provider():
    def too_large():
        return providers.ProviderError(
            "HTTP 413 from groq: Request too large ... Limit 3000 TPM",
            retryable=False, status=413,
        )

    groq = FakeOpenAIProvider("groq", [too_large(), too_large()])
    other = FakeProvider("b", ["from-b"])
    config = make_config(
        chain(("groq", "openai/gpt-oss-120b", "openai"), ("b", "m2", "fb")), max_attempts=1
    )

    result = providers.generate(
        "writer", "p", config=config, providers={"groq": groq, "b": other},
        env=keyed("groq", "b"),
    )

    assert result.provider == "b"
    assert result.value == "from-b"
    assert len(groq.calls) == 2, "one initial call plus one shrink-and-retry, then fall back"
    assert any("413" in fallback for fallback in result.fallbacks)


# --- unchanged behaviour: family guard and failure reasons --------------------


def test_family_guard_and_failure_reason_format_are_unchanged():
    provider = FakeProvider("a", [providers.ProviderError("bad request", retryable=False)])
    config = make_config(chain(("a", "m1", "fa")))
    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "writer", "p", config=config, providers={"a": provider}, env=keyed("a"),
        )
    message = str(excinfo.value)
    assert "all providers failed for role 'writer'" in message
    assert "role=writer a (m1, family=fa): bad request" in message

    assert [call["model"] for call in provider.calls] == ["m1"]

    # The fail-closed verifier guard is unchanged: with no recorded writer
    # family it raises and never calls a provider.
    verifier_config = make_config(chain(("mistral", "m", "mistral")), role="verifier")
    mistral = FakeProvider("mistral", ["never"])
    with pytest.raises(providers.MissingWriterFamilyError):
        providers.generate(
            "verifier", "p", config=verifier_config, providers={"mistral": mistral},
            env=keyed("mistral"), run_state=providers.RunState(),
        )
    assert mistral.calls == []


# --- transport failures are retryable, not crashes ----------------------------


def test_http_post_json_wraps_a_connection_reset_while_reading(monkeypatch):
    class ResettingResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            raise ConnectionResetError(10054, "forcibly closed by the remote host")

    monkeypatch.setattr(
        providers.urllib.request, "urlopen",
        lambda request, timeout: ResettingResponse(),
    )
    with pytest.raises(providers.ProviderError) as excinfo:
        providers.http_post_json("https://api.example/x", {"a": 1}, {})
    assert excinfo.value.retryable is True
    assert "ConnectionResetError" in str(excinfo.value)


def test_http_post_json_wraps_an_incomplete_read(monkeypatch):
    class TruncatedResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            raise http.client.IncompleteRead(b"partial")

    monkeypatch.setattr(
        providers.urllib.request, "urlopen",
        lambda request, timeout: TruncatedResponse(),
    )
    with pytest.raises(providers.ProviderError) as excinfo:
        providers.http_post_json("https://api.example/x", {"a": 1}, {})
    assert excinfo.value.retryable is True
    assert "IncompleteRead" in str(excinfo.value)


def test_a_connection_reset_from_a_provider_is_retried_then_falls_back():
    first = FakeProvider("a", [ConnectionResetError(10054, "reset")] * 3)
    second = FakeProvider("b", ["from-b"])
    config = make_config(chain(("a", "m1", "fa"), ("b", "m2", "fb")))

    result = providers.generate(
        "writer", "p", config=config, providers={"a": first, "b": second},
        env=keyed("a", "b"), sleep=lambda _d: None,
    )

    assert result.provider == "b"
    assert result.value == "from-b"
    assert len(first.calls) == 3, "a transport error uses the configured retries"
    assert any("ConnectionResetError" in fallback for fallback in result.fallbacks)


def test_a_programming_error_is_never_retried():
    provider = FakeProvider("a", [TypeError("a real bug")])
    config = make_config(chain(("a", "m1", "fa")))

    with pytest.raises(TypeError, match="a real bug"):
        providers.generate(
            "writer", "p", config=config, providers={"a": provider}, env=keyed("a"),
            sleep=lambda _d: None,
        )

    assert len(provider.calls) == 1, "a programming error is not retried"


# --- one clock per role: hung attempts, socket timeout, deadline --------------


def test_a_hung_attempt_is_retried_once_then_the_next_provider_is_used():
    class HangingProvider(providers.Provider):
        name = "hang"
        env_key = "HANG_KEY"

        def __init__(self):
            self.calls = 0

        def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
            self.calls += 1
            time.sleep(0.5)
            return providers.Completion(text="late", finish_reason="stop")

    hang = HangingProvider()
    other = FakeProvider("b", ["from-b"])
    config = make_config(chain(("hang", "m", "fh"), ("b", "m2", "fb")))
    config["provider"] = {"max_call_seconds": {"writer": 0.05}}

    started = time.monotonic()
    result = providers.generate(
        "writer", "p", config=config, providers={"hang": hang, "b": other},
        env=keyed("hang", "b"), sleep=lambda _d: None,
    )
    elapsed = time.monotonic() - started

    assert result.provider == "b"
    assert result.value == "from-b"
    assert hang.calls == 2, "a hung attempt is retried at most once before falling back"
    assert elapsed < 0.4, "each abandoned attempt costs max_call_seconds, not the worker's sleep"


def test_the_transport_socket_timeout_matches_the_per_attempt_timeout(monkeypatch):
    captured = {}

    def fake_post(url, payload, headers, timeout=60):
        captured["timeout"] = timeout
        return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(providers, "http_post_json", fake_post)
    config = make_config(
        [{"provider": "groq", "model": "openai/gpt-oss-120b", "family": "openai"}]
    )
    config["provider"] = {"max_call_seconds": {"writer": 7.0}}

    result = providers.generate(
        "writer", "p", config=config, providers={"groq": providers.GroqProvider()},
        env={"GROQ_API_KEY": "k"},
    )

    assert result.value == "ok"
    assert captured["timeout"] == 7.0, "the socket timeout equals min(max_call, role time left)"


def test_the_role_deadline_caps_backoff_sleeps_and_total_time(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr(providers.time, "monotonic", lambda: clock["now"])
    slept = []

    def fake_sleep(delay):
        slept.append(delay)
        clock["now"] += delay

    class AlwaysFailing(providers.Provider):
        name = "a"
        env_key = "A_KEY"

        def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
            raise providers.ProviderError("flaky", retryable=True)

    config = make_config(chain(("a", "m1", "fa")), max_attempts=10)
    config["provider"] = {"max_role_seconds": {"writer": 10}}

    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "writer", "p", config=config, providers={"a": AlwaysFailing()},
            env=keyed("a"), sleep=fake_sleep,
        )

    assert "max_role_seconds" in str(excinfo.value)
    assert clock["now"] <= 10, "the role never runs past its deadline"
    assert sum(slept) <= 10, "backoff sleeps are capped to the role time left"


def test_a_verifier_connection_reset_is_retried_and_succeeds_without_falling_back():
    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google")),
            "verifier": chain(("mistral", "m", "mistral"), ("gemini", "g", "google")),
        },
        "retry": {"max_attempts": 3, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }
    gemini = FakeProvider("gemini", ["written"])
    mistral = FakeProvider("mistral", [ConnectionResetError("reset"), "verified"])
    run = providers.RunState()

    providers.generate(
        "writer", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )
    result = providers.generate(
        "verifier", "p", config=config, providers={"gemini": gemini, "mistral": mistral},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )

    assert result.provider == "mistral"
    assert result.value == "verified"
    assert result.fallbacks == [], "a transient reset is retried, not a fallback"
    assert len(mistral.calls) == 2, "the reset attempt is retried once on the same provider"
    assert len(gemini.calls) == 1, "gemini served the writer only; no verifier fallback"


def test_a_verifier_that_always_resets_skips_at_the_role_deadline(monkeypatch):
    clock = {"now": 0.0}
    monkeypatch.setattr(providers.time, "monotonic", lambda: clock["now"])
    call_times = []

    class ResettingProvider(providers.Provider):
        name = "mistral"
        env_key = "MISTRAL_KEY"

        def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
            call_times.append(clock["now"])
            raise ConnectionResetError("reset")

    config = {
        "roles": {
            "writer": chain(("gemini", "g", "google")),
            "verifier": chain(("mistral", "m", "mistral")),
        },
        "retry": {"max_attempts": 100, "base_delay_seconds": 1, "max_delay_seconds": 30},
        "provider": {"max_role_seconds": {"verifier": 10}},
    }
    gemini = FakeProvider("gemini", ["written"])
    run = providers.RunState()
    providers.generate(
        "writer", "p", config=config,
        providers={"gemini": gemini, "mistral": ResettingProvider()},
        env=keyed("gemini", "mistral"), run_state=run, sleep=lambda _d: None,
    )

    with pytest.raises(providers.SkipRun) as excinfo:
        providers.generate(
            "verifier", "p", config=config,
            providers={"gemini": gemini, "mistral": ResettingProvider()},
            env=keyed("gemini", "mistral"), run_state=run,
            sleep=lambda delay: clock.__setitem__("now", clock["now"] + delay),
        )

    assert "max_role_seconds" in str(excinfo.value)
    assert call_times, "the verifier provider was tried at least once"
    assert all(t < 10 for t in call_times), "no provider call happens past the role deadline"
    assert clock["now"] <= 10, "the role never runs past max_role_seconds"



def test_anthropic_provider_builds_a_messages_request_and_reads_the_reply():
    from pipeline.providers import AnthropicProvider

    provider = AnthropicProvider()
    url, payload, headers = provider.prepare(
        "claude-haiku-5-5", "hello", "key", None,
        {"max_completion_tokens": 100, "response_format": "json_object", "bogus": 1},
    )
    assert url == "https://api.anthropic.com/v1/messages"
    assert headers["x-api-key"] == "key" and headers["anthropic-version"]
    assert payload["max_tokens"] == 100
    assert "JSON object" in payload["messages"][0]["content"]
    done = provider.extract({
        "content": [{"type": "text", "text": "{\"a\": 1}"}],
        "stop_reason": "end_turn", "usage": {"input_tokens": 1},
    })
    assert done.text == "{\"a\": 1}" and done.finish_reason == "end_turn"
    cut = provider.extract({"content": [{"type": "text", "text": "x"}], "stop_reason": "max_tokens"})
    assert cut.finish_reason == "length"



# --- a truncated verifier reply falls back to the next verifier ----------------


def _verifier_config(*triples):
    return {
        "roles": {"verifier": chain(*triples)},
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30, "length_retries": 0},
    }


def test_truncated_verifier_falls_back_to_the_next_verifier():
    groq = FakeProvider("groq", [providers.Completion(text='{"clauses": [', finish_reason="length")])
    claude = FakeProvider("claude", ['{"clauses": []}'])
    result = providers.generate(
        "verifier", "p", config=_verifier_config(("groq", "oss", "openai"), ("claude", "haiku", "anthropic")),
        providers={"groq": groq, "claude": claude}, env=keyed("groq", "claude"),
        run_state=_run_with_writer_family("google"), sleep=lambda _d: None,
    )
    assert (result.provider, result.family) == ("claude", "anthropic")
    assert result.value == '{"clauses": []}'
    assert result.finish_reason == "stop"
    assert claude.calls[0]["prompt"] == "p", "the next verifier gets the same, full prompt"
    assert any("finish_reason=length" in f for f in result.fallbacks)


def test_every_verifier_truncating_skips_the_run():
    first = FakeProvider("groq", [providers.Completion(text="{", finish_reason="length")])
    second = FakeProvider("claude", [providers.Completion(text="{", finish_reason="length")])
    with pytest.raises(providers.SkipRun) as raised:
        providers.generate(
            "verifier", "p", config=_verifier_config(("groq", "oss", "openai"), ("claude", "haiku", "anthropic")),
            providers={"groq": first, "claude": second}, env=keyed("groq", "claude"),
            run_state=_run_with_writer_family("google"), sleep=lambda _d: None,
        )
    assert raised.value.role == "verifier"
    assert len(first.calls) == 1 and len(second.calls) == 1


def test_truncation_fallback_never_reaches_a_verifier_of_the_writers_family():
    groq = FakeProvider("groq", [providers.Completion(text="{", finish_reason="length")])
    gemini = FakeProvider("gemini", ['{"clauses": []}'])
    with pytest.raises(providers.SkipRun):
        providers.generate(
            "verifier", "p", config=_verifier_config(("groq", "oss", "openai"), ("gemini", "flash", "google")),
            providers={"groq": groq, "gemini": gemini}, env=keyed("groq", "gemini"),
            run_state=_run_with_writer_family("google"), sleep=lambda _d: None,
        )
    assert gemini.calls == [], "the writer's own family must never verify, even as a fallback"


def test_truncated_writer_output_is_still_returned_unchanged():
    # The fallback is only for the verifier: the writer's truncation handling is unchanged.
    writer = FakeProvider("a", [providers.Completion(text="half a draft", finish_reason="length")])
    nxt = FakeProvider("b", ["full draft"])
    config = make_config(chain(("a", "m", "fa"), ("b", "m2", "fb")), max_attempts=1)
    result = providers.generate("writer", "p", config=config, providers={"a": writer, "b": nxt}, env=keyed("a", "b"))
    assert result.finish_reason == "length" and result.value == "half a draft"
    assert nxt.calls == []
