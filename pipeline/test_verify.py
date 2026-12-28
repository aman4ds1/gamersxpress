import json

import pytest

import providers
import verify as verify_module


ARTICLE = "## Price\nThe console costs $499.\n"


def claim(value="The console costs $499", source_url="https://news.xbox.com/a"):
    return {
        "claim": "Console price",
        "value": value,
        "source_url": source_url,
        "confidence": 0.9,
        "kind": "confirmed",
    }


def sheet(*claims, id="story-1"):
    return {
        "id": id,
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "Xbox Wire",
                "link": "https://news.xbox.com/a",
                "tier": 1,
                "owner": "microsoft",
                "region": "global",
            }
        ],
        "claims": list(claims) or [claim()],
    }


def config(whitelist=None):
    return {"list_markers": verify_module.DEFAULT_LIST_MARKERS, "whitelist": whitelist or []}


def model(clauses=None, unsupported=None, rumors=None, regional=None, costs=None, labels=None, categories=None):
    return {
        "clauses": clauses
        if clauses is not None
        else [{"clause": "The console costs $499", "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}],
        "unsupported_claims": unsupported or [],
        "rumors_stated_as_fact": rumors or [],
        "unsupported_regional": regional or [],
        "costs_described_as_received": costs or [],
        "invented_labels": labels or [],
        "category_claims": categories or [],
    }


def make_generate(value, *, finish_reason=None, usage=None, raw=None):
    def generate(role, prompt, *, run_state=None, **kwargs):
        return providers.Generation(
            role=role,
            provider="mistral",
            model="m",
            family="mistral",
            value=value,
            finish_reason=finish_reason,
            usage=usage,
            raw=raw,
        )

    return generate


# --- passing article ---------------------------------------------------------


def test_correct_article_passes(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True
    assert report.unmatched_numbers == []
    assert report.unsupported == []
    assert report.error is None
    assert (tmp_path / "verify-story-1.json").is_file()


def test_report_uses_facts_id_and_families(tmp_path):
    run_state = providers.RunState()
    run_state.record(providers.Generation("writer", "gemini", "g", "google", "DRAFT"))
    verify_module.verify(
        ARTICLE,
        sheet(id="abc"),
        run_state=run_state,
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    data = json.loads((tmp_path / "verify-abc.json").read_text(encoding="utf-8"))
    assert data["id"] == "abc"
    assert data["passed"] is True
    assert data["writer_family"] == "google"
    assert data["verifier_family"] == "mistral"
    assert data["verifier_provider"] == "mistral"


def test_report_records_both_writer_families_after_a_repair(tmp_path):
    run_state = providers.RunState()
    run_state.record(providers.Generation("writer", "gemini", "g", "google", "DRAFT"))
    run_state.record(providers.Generation("writer", "groq", "o", "openai", "REPAIRED"))
    verify_module.verify(
        ARTICLE,
        sheet(id="abc"),
        run_state=run_state,
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    data = json.loads((tmp_path / "verify-abc.json").read_text(encoding="utf-8"))
    # The repaired text's family is the one checked against; both are recorded.
    assert data["writer_family"] == "openai"
    assert data["writer_families"] == ["google", "openai"]


def test_explicit_id_overrides_facts_id(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(id="from-sheet"),
        id="from-arg",
        run_state=providers.RunState(),
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.id == "from-arg"
    assert (tmp_path / "verify-from-arg.json").is_file()


def test_verifier_json_wrapped_in_prose_is_parsed(tmp_path):
    text = "Here is the result:\n" + json.dumps(model()) + "\n"
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(text),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True


# --- failing articles --------------------------------------------------------


def test_wrong_price_fails_code_check_even_if_model_agrees(tmp_path):
    article = "## Price\nThe console costs $599.\n"
    report = verify_module.verify(
        article,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(
            model([{"clause": "The console costs $599", "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}])
        ),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "$599" in report.unmatched_numbers


def test_invented_claim_fails_model_check(tmp_path):
    payload = model(
        clauses=[
            {"clause": "Free games forever", "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"}
        ],
        unsupported=["Free games forever"],
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "Free games forever" in report.unsupported


def anticheat_sheet():
    claims = [
        {
            "claim": f"Claim {i}",
            "value": f"Value {i}",
            "source_url": "https://tomshardware.example/arc-raiders",
            "confidence": 0.95,
            "kind": "confirmed",
        }
        for i in range(1, 10)
    ]
    claims += [
        {
            "claim": "Developer using AI anti-cheat for Arc Raiders",
            "value": (
                "Embark Studios is training in-house AI models using machine-learning "
                "and other data to detect cheating in Arc Raiders"
            ),
            "source_url": "https://tomshardware.example/arc-raiders",
            "confidence": 0.95,
            "kind": "confirmed",
        },
        {
            "claim": "Use of Denuvo anti-cheat",
            "value": "Embark Studios uses kernel-level anti-cheat from Denuvo",
            "source_url": "https://tomshardware.example/arc-raiders",
            "confidence": 0.95,
            "kind": "confirmed",
        },
        {
            "claim": "Detects cheaters using Anybrain's AI service",
            "value": "Embark Studios detects cheaters using Anybrain's AI service",
            "source_url": "https://tomshardware.example/arc-raiders",
            "confidence": 0.95,
            "kind": "confirmed",
        },
    ]
    return {
        "id": "arc-raiders-anticheat",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "Tom's Hardware",
                "link": "https://tomshardware.example/arc-raiders",
                "tier": 2,
                "owner": "future-plc",
                "region": "global",
            }
        ],
        "claims": claims,
    }


ANTICHEAT_SENTENCE = "Legitimate players receive increased security via Denuvo and AI anti-cheat."


def test_unsupported_benefit_sentence_fails_against_facts_F10_to_F12(tmp_path):
    payload = model(
        clauses=[
            {
                "clause": "Embark trains in-house AI models to detect cheating",
                "fact_ids": ["F10"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            },
            {
                "clause": "Uses kernel-level anti-cheat from Denuvo",
                "fact_ids": ["F11"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            },
            {
                "clause": "Detects cheaters using Anybrain's AI service",
                "fact_ids": ["F12"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            },
            {
                "clause": ANTICHEAT_SENTENCE,
                "fact_ids": [],
                "match": "none",
                "exceeds_facts": False,
                "difference": "the sheet does not say players receive security",
            },
        ],
        unsupported=[ANTICHEAT_SENTENCE],
    )
    report = verify_module.verify(
        ANTICHEAT_SENTENCE + "\n",
        anticheat_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert report.unmatched_numbers == []
    assert ANTICHEAT_SENTENCE in report.unsupported


def test_rumor_stated_as_fact_fails(tmp_path):
    payload = model(rumors=["A sequel is coming"])
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "A sequel is coming" in report.unsupported


# --- clause granularity and wording flags ------------------------------------


def dmz_sheet():
    return {
        "id": "dmz-1",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "Eurogamer",
                "link": "https://eurogamer.example/dmz",
                "tier": 2,
                "owner": "ign-entertainment",
                "region": "uk",
            }
        ],
        "claims": [
            {
                "claim": "Each deployment costs $100,000 DMZ Cash",
                "value": "$100,000 DMZ Cash",
                "source_url": "https://eurogamer.example/dmz",
                "confidence": 0.95,
                "kind": "confirmed",
            }
        ],
    }


DMZ_ARTICLE = "Deploy with vehicles or cash, and each deployment costs $100,000 DMZ Cash.\n"


def test_clause_level_check_flags_unsupported_part_of_mixed_sentence(tmp_path):
    payload = model(
        clauses=[
            {"clause": "Deploy with vehicles or cash", "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"},
            {
                "clause": "each deployment costs $100,000 DMZ Cash",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            },
        ],
        unsupported=["Deploy with vehicles or cash"],
    )
    report = verify_module.verify(
        DMZ_ARTICLE,
        dmz_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.unsupported == ["Deploy with vehicles or cash"]
    assert len(report.model_sentences) == 2
    assert report.model_sentences[1]["fact_ids"] == ["F1"]


def test_cost_described_as_received_fails(tmp_path):
    article = "Players get $100,000 DMZ Cash to deploy.\n"
    payload = model(
        clauses=[
            {
                "clause": "Players get $100,000 DMZ Cash to deploy",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            }
        ],
        costs=["Players get $100,000 DMZ Cash to deploy"],
    )
    report = verify_module.verify(
        article,
        dmz_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "Players get $100,000 DMZ Cash to deploy" in report.unsupported


def test_invented_label_mid_tier_options_fails(tmp_path):
    article = "Mid-tier options cost $100,000 DMZ Cash.\n"
    payload = model(
        clauses=[
            {
                "clause": "Mid-tier options cost $100,000 DMZ Cash",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            }
        ],
        labels=["mid-tier options"],
    )
    report = verify_module.verify(
        article,
        dmz_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "mid-tier options" in report.unsupported


def test_category_claim_fails(tmp_path):
    article = "The extraction shooter deployment costs $100,000 DMZ Cash.\n"
    payload = model(
        clauses=[
            {
                "clause": "The extraction shooter deployment costs $100,000 DMZ Cash",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            }
        ],
        categories=["the game is an extraction shooter"],
    )
    report = verify_module.verify(
        article,
        dmz_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "the game is an extraction shooter" in report.unsupported


def test_unsupported_list_is_deduplicated(tmp_path):
    payload = model(
        clauses=[
            {"clause": "Each deployment costs $100,000 DMZ Cash", "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"}
        ],
        unsupported=["Each deployment costs $100,000 DMZ Cash"],
        costs=["Each deployment costs $100,000 DMZ Cash"],
    )
    report = verify_module.verify(
        DMZ_ARTICLE,
        dmz_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.unsupported == ["Each deployment costs $100,000 DMZ Cash"]


def test_supported_clause_without_cited_fact_fails(tmp_path):
    payload = model(
        clauses=[{"clause": "The console costs $499", "fact_ids": [], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.error is not None
    assert "without a cited fact_id" in report.error


def test_unsupported_regional_fails(tmp_path):
    payload = model(regional=["Rs 39,999 in India"])
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "Rs 39,999 in India" in report.unsupported


def test_malformed_verifier_output_fails(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate("no json here"),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.error is not None
    assert "not valid JSON" in report.error


def test_schema_invalid_verifier_output_fails(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate({"clauses": "nope"}),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.error is not None
    assert "schema" in report.error


# --- failure classification and report fields --------------------------------


def test_truncated_output_is_a_failure_and_never_parsed(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(
            '{"clauses":[{"clause":"The console costs $49', finish_reason="length",
            usage={"prompt_tokens": 10, "completion_tokens": 5}, raw={"choices": []},
        ),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "verifier_output_invalid"
    assert report.finish_reason == "length"
    assert "truncated" in report.error
    data = json.loads((tmp_path / "verify-story-1.json").read_text(encoding="utf-8"))
    assert data["failure_reason"] == "verifier_output_invalid"
    assert data["finish_reason"] == "length"
    assert data["token_usage"] == {"prompt_tokens": 10, "completion_tokens": 5}
    assert data["raw_response"] == {"choices": []}


def test_empty_output_classified_as_verifier_output_invalid(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(""),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "verifier_output_invalid"
    assert "no output" in report.error


def test_malformed_verifier_output_is_verifier_output_invalid(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate("no json here"),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.failure_reason == "verifier_output_invalid"


def test_supported_clause_with_unknown_fact_id_fails(tmp_path):
    payload = model(
        clauses=[{"clause": "The console costs $499", "fact_ids": ["F99"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "verifier_output_invalid"
    assert "fact_id not in the sheet" in report.error


def test_unsupported_article_is_article_rejected(tmp_path):
    payload = model(
        clauses=[{"clause": "The console costs $499", "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        "The console costs $599 and a $899 bundle.\n",
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    data = json.loads((tmp_path / "verify-story-1.json").read_text(encoding="utf-8"))
    assert data["failure_reason"] == "article_rejected"


def test_invented_claim_is_article_rejected(tmp_path):
    payload = model(
        clauses=[
            {"clause": "Free games forever", "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"}
        ],
        unsupported=["Free games forever"],
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert report.error is None


def test_passing_report_has_no_failure_reason(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True
    assert report.failure_reason is None


def test_build_prompt_numbers_facts_and_cites_ids():
    prompt = verify_module.build_prompt("Body.", sheet(claim("The console costs $499")))
    assert "F1: 'Console price'" in prompt
    assert "[kind confirmed]" in prompt
    assert "fact_ids" in prompt
    assert "match" in prompt


# --- family guard ------------------------------------------------------------


class StubProvider(providers.Provider):
    name = "stub"
    env_key = "STUB_API_KEY"

    def complete(self, *args, **kwargs):
        raise AssertionError("provider must not be called")


def guard_config(family="google"):
    return {
        "roles": {"verifier": [{"provider": "stub", "model": "s", "family": family}]},
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30},
    }


def test_verifier_without_writer_family_is_refused(tmp_path):
    with pytest.raises(providers.MissingWriterFamilyError):
        verify_module.verify(
            ARTICLE,
            sheet(),
            run_state=None,
            config=guard_config(),
            providers={"stub": StubProvider()},
            env={"STUB_API_KEY": "x"},
            dry_run=False,
            sleep=lambda _delay: None,
            report_dir=tmp_path,
            verify_config=config(),
        )
    assert not (tmp_path / "verify-story-1.json").exists()


def test_same_family_verifier_is_skipped(tmp_path):
    run_state = providers.RunState()
    run_state.record(providers.Generation("writer", "stub", "s", "google", "DRAFT"))
    with pytest.raises(providers.SkipRun):
        verify_module.verify(
            ARTICLE,
            sheet(),
            run_state=run_state,
            config=guard_config(),
            providers={"stub": StubProvider()},
            env={"STUB_API_KEY": "x"},
            dry_run=False,
            sleep=lambda _delay: None,
            report_dir=tmp_path,
            verify_config=config(),
        )
    assert not (tmp_path / "verify-story-1.json").exists()


# --- value extraction and normalization --------------------------------------


def test_extract_values_normalizes_prices():
    tokens = [value["token"] for value in verify_module.extract_values("$1,299 or $1.3k", config())]
    assert "1299" in tokens
    assert "1300" in tokens


def test_extract_values_percent_spec_and_resolution():
    tokens = {
        value["token"]
        for value in verify_module.extract_values("50% faster, 16 GB at 1920x1080", config())
    }
    assert "50%" in tokens
    assert "16gb" in tokens
    assert "1920x1080" in tokens


def test_extract_values_model_number():
    tokens = {value["token"] for value in verify_module.extract_values("RTX 4090", config())}
    assert "rtx4090" in tokens


def test_extract_values_dates_become_iso():
    tokens = [
        value["token"]
        for value in verify_module.extract_values("On Oct 9, 2026 and 2026-10-09", config())
    ]
    assert tokens.count("D:2026-10-09") == 2


def test_extract_values_ignores_urls():
    tokens = [value["token"] for value in verify_module.extract_values("see https://x.example/2026", config())]
    assert tokens == []


def test_list_markers_are_not_read_as_numbers():
    tokens = [value["token"] for value in verify_module.extract_values("1. First item", config())]
    assert tokens == []


# --- code check --------------------------------------------------------------


def test_code_check_passes_when_values_match_facts():
    result = verify_module.code_check(ARTICLE, sheet(), config())
    assert result["ok"] is True
    assert result["unmatched"] == []
    assert result["checked"] == 1


def test_code_check_reports_unmatched_numbers():
    result = verify_module.code_check("The console costs $599.", sheet(), config())
    assert result["ok"] is False
    assert "$599" in result["unmatched"]


def test_code_check_ignores_front_matter():
    article = "---\ntitle: A $999 rumor\n---\nThe console costs $499.\n"
    result = verify_module.code_check(article, sheet(), config())
    assert result["ok"] is True


def test_whitelist_ignores_year_in_heading():
    cfg = config([{"pattern": r"^(?:19|20)\d{2}$", "context": r"^#{1,6}\s"}])
    result = verify_module.code_check("## 2026 roadmap\nThe console costs $499.\n", sheet(), cfg)
    assert result["ok"] is True


def test_year_outside_heading_is_not_whitelisted():
    cfg = config([{"pattern": r"^(?:19|20)\d{2}$", "context": r"^#{1,6}\s"}])
    result = verify_module.code_check("In 2026 the console costs $499.\n", sheet(), cfg)
    assert result["ok"] is False
    assert "2026" in result["unmatched"]


# --- dates -------------------------------------------------------------------

SINGLE_DATE_FORMS = [
    "October 13",
    "13 October",
    "13th October",
    "October 13th",
]

RANGE_DATE_FORMS = [
    "13th to 20th October",
    "October 13 to October 20",
    "Oct 13-20",
]


def date_sheet(form):
    return sheet(claim(value=form))


@pytest.mark.parametrize("form", SINGLE_DATE_FORMS + RANGE_DATE_FORMS)
def test_each_date_form_matches_facts_in_the_same_form(form):
    assert verify_module.code_check(form, date_sheet(form), config())["ok"]


def test_dates_match_across_formats_ordinals_and_order():
    facts = date_sheet("13th to 20th October")
    for form in RANGE_DATE_FORMS:
        assert verify_module.code_check(form, facts, config())["ok"], form

    facts = date_sheet("October 13")
    for form in SINGLE_DATE_FORMS:
        assert verify_module.code_check(form, facts, config())["ok"], form


def test_weekday_prefixed_date_variants_match():
    assert verify_module.code_check("Thursday, October 13", date_sheet("October 13"), config())["ok"]
    assert verify_module.code_check("Thursday, October 13", date_sheet("13 October"), config())["ok"]
    assert verify_module.code_check("Sat 13th to 20th October", date_sheet("Oct 13-20"), config())["ok"]
    assert verify_module.code_check("Friday, Oct 13-20", date_sheet("13th to 20th October"), config())["ok"]


def test_year_matches_only_when_both_sides_state_it():
    facts = date_sheet("13 October 2026")
    assert verify_module.code_check("October 13, 2026", facts, config())["ok"]
    assert verify_module.code_check("October 13", facts, config())["ok"]
    assert verify_module.code_check("13 October 2026", facts, config())["ok"]
    assert verify_module.code_check("October 13, 2025", facts, config())["ok"] is False

    facts = date_sheet("October 13")
    assert verify_module.code_check("October 13, 2026", facts, config())["ok"]


def test_article_date_absent_from_facts_still_fails():
    result = verify_module.code_check("It ships October 21.", date_sheet("13th to 20th October"), config())
    assert result["ok"] is False
    assert "October 21" in result["unmatched"]

    result = verify_module.code_check("It ships Oct 13-20.", date_sheet("October 21"), config())
    assert result["ok"] is False
    assert "Oct 13-20" in result["unmatched"]


def test_different_month_still_fails():
    result = verify_module.code_check("It ships November 13.", date_sheet("October 13"), config())
    assert result["ok"] is False
    assert "November 13" in result["unmatched"]


def test_ordinal_in_non_date_context_creates_no_date():
    result = verify_module.code_check(
        "On the 3rd attempt it worked.", date_sheet("October 13"), config()
    )
    assert result["ok"] is True
    assert result["checked"] == 0


def test_bare_day_number_inside_date_range_is_covered_by_dates():
    facts = date_sheet("13th to 20th October")
    result = verify_module.code_check("Available from October 13 to October 20.", facts, config())
    assert result["ok"] is True
    assert result["checked"] == 2


# --- duplicate Sources -------------------------------------------------------


def test_find_sources_heading_detects_body_section():
    article = ARTICLE + "## Sources\n- [Xbox Wire](https://news.xbox.com/a)\n"
    assert verify_module.find_sources_heading(article) == "## Sources"


def test_find_sources_heading_is_case_insensitive_and_any_level():
    assert verify_module.find_sources_heading("### sources\n") == "### sources"
    assert verify_module.find_sources_heading("#  SOURCES  \n") == "#  SOURCES"


def test_find_sources_heading_ignores_front_matter_sources():
    article = "---\nsources:\n  - name: Xbox Wire\n    url: https://news.xbox.com/a\n---\nBody text.\n"
    assert verify_module.find_sources_heading(article) is None


def test_find_sources_heading_ignores_unrelated_heading():
    assert verify_module.find_sources_heading("## Sources of revenue\n") is None
    assert verify_module.find_sources_heading("The sources say nothing.\n") is None


def test_body_sources_section_fails_verification(tmp_path):
    article = ARTICLE + "## Sources\n- [Xbox Wire](https://news.xbox.com/a)\n"
    report = verify_module.verify(
        article,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.duplicate_sources == "## Sources"
    assert json.loads((tmp_path / "verify-story-1.json").read_text(encoding="utf-8"))[
        "duplicate_sources"
    ] == "## Sources"


def test_body_sources_section_fails_even_when_values_and_model_pass(tmp_path):
    article = ARTICLE + "## Sources\n- [Xbox Wire](https://news.xbox.com/a)\n"
    report = verify_module.verify(
        article,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.unmatched_numbers == []
    assert report.unsupported == []
    assert report.error is None
    assert report.passed is False


def test_duplicate_sources_is_none_when_body_has_none(tmp_path):
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(model()),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.duplicate_sources is None
    assert report.passed is True


# --- config ------------------------------------------------------------------


def test_load_verify_config_reads_whitelist(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "verify:\n"
        "  list_markers: '^\\s*[-*]\\s+'\n"
        "  number_whitelist:\n"
        "    - pattern: '^19\\d{2}$'\n"
        "    - pattern: '^20\\d{2}$'\n"
        "      context: '^#'\n",
        encoding="utf-8",
    )
    cfg = verify_module.load_verify_config(path)
    assert cfg["list_markers"] == r"^\s*[-*]\s+"
    assert cfg["whitelist"][0] == {"pattern": r"^19\d{2}$", "context": None}
    assert cfg["whitelist"][1] == {"pattern": r"^20\d{2}$", "context": "^#"}


def test_load_verify_config_defaults_when_absent(tmp_path):
    cfg = verify_module.load_verify_config(tmp_path / "missing.yaml")
    assert cfg["list_markers"] == verify_module.DEFAULT_LIST_MARKERS
    assert cfg["whitelist"] == []


def test_shipped_config_whitelists_year_in_heading():
    cfg = verify_module.load_verify_config()
    result = verify_module.code_check("## 2026 roadmap\nThe console costs $499.\n", sheet(), cfg)
    assert result["ok"] is True


def test_load_verify_config_reads_relative_time_words(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("verify:\n  relative_time_words:\n    - today\n    - soon\n", encoding="utf-8")
    cfg = verify_module.load_verify_config(path)
    assert cfg["relative_time_words"] == ("today", "soon")


def test_load_verify_config_defaults_relative_time_words(tmp_path):
    cfg = verify_module.load_verify_config(tmp_path / "missing.yaml")
    assert cfg["relative_time_words"] == verify_module.DEFAULT_RELATIVE_TIME_WORDS


# --- strict verifier clauses -------------------------------------------------


def statement_sheet():
    return {
        "id": "stm-1",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "Famitsu",
                "link": "https://famitsu.example/tokon",
                "tier": 1,
                "owner": "kadokawa",
                "region": "jp",
            }
        ],
        "claims": [
            {
                "claim": "Phoenix Cyclops was added as DLC rather than a day-one fighter",
                "value": "Phoenix Cyclops was added as DLC rather than a day-one fighter",
                "source_url": "https://famitsu.example/tokon",
                "confidence": 0.9,
                "kind": "statement",
                "origin": "Takeshi Yamanaka",
                "affiliation": "Capcom",
            }
        ],
    }


WRONG_SPEAKER_CLAUSE = (
    "The decision to launch Phoenix Cyclops as DLC rather than a day-one fighter "
    "was explained by the narrative team"
)
RIGHT_SPEAKER_CLAUSE = (
    "Takeshi Yamanaka said Phoenix Cyclops was added as DLC rather than a day-one fighter"
)


def test_statement_clause_crediting_the_wrong_speaker_is_unsupported(tmp_path):
    payload = model(
        clauses=[
            {"clause": WRONG_SPEAKER_CLAUSE, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}
        ]
    )
    report = verify_module.verify(
        WRONG_SPEAKER_CLAUSE + ".\n",
        statement_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert WRONG_SPEAKER_CLAUSE in report.unsupported


def test_statement_clause_naming_the_speaker_passes(tmp_path):
    payload = model(
        clauses=[
            {"clause": RIGHT_SPEAKER_CLAUSE, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}
        ]
    )
    report = verify_module.verify(
        RIGHT_SPEAKER_CLAUSE + ".\n",
        statement_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True


NVIDIA_CLAUSE = "Production of RTX 5090 has not been discontinued"
NVIDIA_SENTENCE = (
    "Nvidia stated that although there are other variants of the RTX 5090 chip, "
    "production has not been discontinued and the company will continue to ship the RTX 5090."
)


def nvidia_statement_sheet():
    return {
        "id": "stm-nvidia",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "CNA",
                "link": "https://cna.example/nvidia",
                "tier": 1,
                "region": "global",
            }
        ],
        "claims": [
            {
                "claim": "Nvidia stated production of RTX 5090 has not been discontinued",
                "value": NVIDIA_CLAUSE,
                "source_url": "https://cna.example/nvidia",
                "confidence": 0.9,
                "kind": "statement",
                "origin": "Nvidia",
                "affiliation": "Nvidia",
                "speaker": "Nvidia",
                "speaker_type": "organization",
            }
        ],
    }


def run_statement_check(tmp_path, article, clause, facts=None):
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            }
        ]
    )
    return verify_module.verify(
        article,
        facts or nvidia_statement_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )


def test_statement_clause_credited_by_containing_sentence_passes(tmp_path):
    report = run_statement_check(tmp_path, NVIDIA_SENTENCE + "\n", NVIDIA_CLAUSE)

    assert report.passed is True
    assert f"speaker named in sentence: {NVIDIA_CLAUSE}" in report.notes


def test_statement_clause_without_a_speaker_in_its_sentence_is_unsupported(tmp_path):
    sentence = "Production has not been discontinued."
    report = run_statement_check(tmp_path, sentence + "\n", NVIDIA_CLAUSE)

    assert report.passed is False
    assert NVIDIA_CLAUSE in report.unsupported
    detail = next(item for item in report.unsupported_detail if item["clause"] == NVIDIA_CLAUSE)
    assert detail["sentence"] == sentence


def test_statement_clause_naming_only_the_surname_passes(tmp_path):
    clause = "Yamanaka said Phoenix Cyclops was added as DLC rather than a day-one fighter"
    report = run_statement_check(
        tmp_path,
        "Yamanaka said Phoenix Cyclops was added as DLC rather than a day-one fighter.\n",
        clause,
        statement_sheet(),
    )

    assert report.passed is True


def test_statement_clause_carried_by_another_speakers_sentence_is_unsupported(tmp_path):
    sentence = "Leakers said production of RTX 5090 has not been discontinued."
    report = run_statement_check(tmp_path, sentence + "\n", NVIDIA_CLAUSE)

    assert report.passed is False
    assert NVIDIA_CLAUSE in report.unsupported
    detail = next(item for item in report.unsupported_detail if item["clause"] == NVIDIA_CLAUSE)
    assert detail["sentence"] == sentence


def test_statement_clause_without_a_matching_sentence_falls_back_to_the_clause(tmp_path):
    clause = "Nvidia said production of RTX 5090 has not been discontinued"
    report = run_statement_check(tmp_path, "Nvidia announced a new graphics card.\n", clause)

    assert report.passed is True


def test_statement_clause_split_from_an_attributed_sentence_passes(tmp_path):
    facts = {
        "id": "stm-fisher",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {"source_name": "CNA", "link": "https://cna.example/fisher", "tier": 1, "region": "global"}
        ],
        "claims": [
            {
                "claim": "Jeff Fisher said the supply crunch is a global problem",
                "value": "The supply crunch is a global problem",
                "source_url": "https://cna.example/fisher",
                "confidence": 0.9,
                "kind": "statement",
                "origin": "Jeff Fisher",
                "affiliation": "CNA",
                "speaker": "Jeff Fisher",
                "speaker_type": "person",
            }
        ],
    }
    clause = "The supply crunch is a global problem"
    report = run_statement_check(
        tmp_path,
        "Jeff Fisher told CNA that the supply crunch is a global problem.\n",
        clause,
        facts,
    )

    assert report.passed is True
    assert f"speaker named in sentence: {clause}" in report.notes


def test_statement_clause_credited_by_a_role_phrase_in_its_sentence_passes(tmp_path):
    article = (
        "Capcom announced new fighters. "
        "The company said Phoenix Cyclops was added as DLC rather than a day-one fighter.\n"
    )
    clause = "Phoenix Cyclops was added as DLC rather than a day-one fighter"
    report = run_statement_check(tmp_path, article, clause, statement_sheet())

    assert report.passed is True
    assert f"speaker named in sentence: {clause}" in report.notes


def style_sheet():
    return {
        "id": "style-1",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {"source_name": "Famitsu", "link": "https://famitsu.example/tokon", "tier": 1, "region": "jp"}
        ],
        "claims": [
            {
                "claim": "A more exciting fighting style",
                "value": "a more exciting fighting style",
                "source_url": "https://famitsu.example/tokon",
                "confidence": 0.9,
                "kind": "confirmed",
            },
            {
                "claim": "The game offers something unexpected",
                "value": "something unexpected",
                "source_url": "https://famitsu.example/tokon",
                "confidence": 0.9,
                "kind": "confirmed",
            },
        ],
    }


def tmr_sheet():
    """A subset-of-fact clause the previous rule wrongly rejected (ASUS X20)."""
    return {
        "id": "tmr-1",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "ASUS Republic of Gamers",
                "link": "https://asus.example/ally",
                "tier": 1,
                "owner": "asus",
                "region": "global",
            }
        ],
        "claims": [
            {
                "claim": "The joystick sensors are magnetic TMR sensors",
                "value": (
                    "Magnetic TMR sensors designed to reduce stick drift and "
                    "maintain a tight 3% dead zone"
                ),
                "source_url": "https://asus.example/ally",
                "confidence": 0.9,
                "kind": "confirmed",
            },
            {
                "claim": "The D-pad is a transforming D-pad",
                "value": (
                    "A transforming D-pad that switches from four-way to "
                    "eight-way movement without tools"
                ),
                "source_url": "https://asus.example/ally",
                "confidence": 0.9,
                "kind": "confirmed",
            },
        ],
    }


def test_partial_match_that_only_states_less_than_its_fact_passes_and_is_noted(tmp_path):
    clause = "The joystick sensors are magnetic TMR sensors"
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1"],
                "match": "partial",
                "exceeds_facts": False,
                "difference": "",
            }
        ]
    )
    report = verify_module.verify(
        clause + ".\n",
        tmr_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True
    assert report.unsupported == []
    assert report.failure_reason is None
    assert any(clause in note for note in report.notes)
    data = json.loads((tmp_path / "verify-tmr-1.json").read_text(encoding="utf-8"))
    assert data["notes"] and clause in data["notes"][0]


def test_clause_merging_facts_with_exceeds_facts_true_fails(tmp_path):
    clause = "an unexpected fighting style"
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1", "F2"],
                "match": "partial",
                "exceeds_facts": True,
                "difference": "merges the exciting style and the unexpected element into a claim no fact states",
            }
        ]
    )
    report = verify_module.verify(
        clause + ".\n",
        style_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_relative_time_word_outside_quotes_is_unsupported(tmp_path):
    clause = "The console launches today"
    payload = model(
        clauses=[{"clause": clause, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        clause + ".\n",
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_relative_time_word_only_in_the_models_paraphrase_is_allowed(tmp_path):
    # The checker's restatement says "currently"; the article sentence does not.
    # The rule judges the article's words, not the checker's.
    clause = "Customers currently in line are no longer guaranteed a unit"
    payload = model(
        clauses=[{"clause": clause, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        "Customers still in line are no longer guaranteed a unit.\n",
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert clause not in report.unsupported


def test_now_inside_a_title_cased_name_is_allowed_but_plain_now_is_not():
    assert verify_module._relative_time_hits("The Now & Later Packs return", ("now",)) == []
    assert verify_module._relative_time_hits("The update is live now", ("now",)) == ["now"]


def test_as_soon_as_is_a_conjunction_not_a_relative_time_word():
    # "as soon as" means "when"; a plain "soon" is still a word that expires.
    words = verify_module.DEFAULT_RELATIVE_TIME_WORDS
    assert verify_module._relative_time_hits("As soon as the batch sells out, the console is out of stock", words) == []
    assert verify_module._relative_time_hits("It restocks as soon as possible", words) == []
    assert verify_module._relative_time_hits("The console ships soon", words) == ["soon"]
    assert verify_module._relative_time_hits("As soon as stock returns, it ships soon", words) == ["soon"]


def test_a_sentence_never_runs_across_a_heading_a_list_item_or_a_blank_line():
    body = (
        "Stock lasts until the batch sells out.\n\n### Pricing\n\n- **US:** $1,049\n- **UK:** $999\n"
        "2) Second step\nstill the same item.\n\nLast paragraph."
    )
    assert verify_module._article_sentences(body) == [
        "Stock lasts until the batch sells out.",
        "### Pricing",
        "- **US:** $1,049",
        "- **UK:** $999",
        "2) Second step\nstill the same item.",
        "Last paragraph.",
    ]


def test_a_supported_list_item_is_not_failed_by_a_time_word_in_the_sentence_above_it(tmp_path):
    # Run 45701430556: the checker supported every price, but the prices were matched to one long "sentence"
    # that ran from "As soon as ..." through the Pricing heading and its list, and its "soon" failed them all.
    price = "The 512GB model costs $1,049"
    stock = "When the batch sells out, the console is out of stock"
    article = (
        "As soon as the batch sells out, the console is out of stock until more units are made.\n\n"
        "### Pricing\n\n- The 512GB model costs $1,049.\n"
    )
    payload = model(
        clauses=[
            {"clause": stock, "fact_ids": ["F1"], "match": "paraphrase", "exceeds_facts": False, "difference": ""},
            {"clause": price, "fact_ids": ["F2"], "match": "exact", "exceeds_facts": False, "difference": ""},
        ]
    )
    report = verify_module.verify(
        article,
        sheet(claim("Once the batch sells out the console is out of stock until more units are made"), claim("The 512GB model costs $1,049")),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert stock not in report.unsupported
    assert price not in report.unsupported


def test_a_time_word_still_fails_its_own_list_item(tmp_path):
    clause = "The 2TB model ships soon"
    article = "Stock is limited.\n\n### Pricing\n\n- The 2TB model ships soon.\n"
    payload = model(clauses=[{"clause": clause, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}])
    report = verify_module.verify(
        article,
        sheet(claim("The 2TB model ships soon")),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert clause in report.unsupported


def _small_overlap_gate(monkeypatch):
    monkeypatch.setattr(
        verify_module.gates, "load_gates_config", lambda *a, **k: {"overlap": {"ngram": 3, "max_ratio": 0.5}}
    )


OVERLAP_BODY = "alpha bravo charlie delta echo foxtrot golf hotel india juliet.\n"


def test_overlap_check_flags_nothing_when_the_draft_is_within_the_publish_limit(monkeypatch):
    # 4 of 8 three-word runs are copied: exactly the gate's limit of 0.5, which the gate allows,
    # even though it is over the 0.75 repair margin (0.375).
    _small_overlap_gate(monkeypatch)
    assert verify_module.overlap_check(OVERLAP_BODY, ["alpha bravo charlie delta echo foxtrot"]) == []


def test_overlap_check_flags_sentences_when_the_draft_is_over_the_publish_limit(monkeypatch):
    # 5 of 8 runs are copied (0.625): over the limit, so the copied sentence goes to the repair.
    _small_overlap_gate(monkeypatch)
    flagged = verify_module.overlap_check(OVERLAP_BODY, ["alpha bravo charlie delta echo foxtrot golf"])
    assert [item["clause"] for item in flagged] == [OVERLAP_BODY.strip()]


TRIBUNAL_FACT = "The case was brought by 23 former employees who say they were sacked for trade union activity, a claim Rockstar denies"
TRIBUNAL_ARTICLE = "The case was brought by 23 former employees who stated they were sacked for trade union activity, which Rockstar denies.\n"
TRIBUNAL_CLAUSE = {
    "clause": "The case was brought by 23 former employees who said they were sacked for trade union activity",
    "fact_ids": ["F1"], "match": "paraphrase", "exceeds_facts": False, "difference": "",
}


def _verify_tribunal(tmp_path, *, clause=TRIBUNAL_CLAUSE, unsupported):
    return verify_module.verify(
        TRIBUNAL_ARTICLE,
        sheet(claim(value=TRIBUNAL_FACT)),
        run_state=providers.RunState(),
        generate=make_generate(model(clauses=[clause], unsupported=unsupported)),
        report_dir=tmp_path,
        verify_config=config(),
    )


def test_unsupported_claim_the_checker_itself_covers_with_a_supported_clause_is_cleared(tmp_path):
    # A real reply: the clause is supported by F1, which says "a claim Rockstar denies", and the
    # same reply lists "Rockstar denies the claim" as an unsupported claim.
    report = _verify_tribunal(tmp_path, unsupported=["Rockstar denies the claim"])
    assert report.passed is True
    assert report.unsupported == []
    assert any("Rockstar denies the claim" in note for note in report.notes)


def test_invented_unsupported_claim_is_kept(tmp_path):
    report = _verify_tribunal(tmp_path, unsupported=["Rockstar paid the dismissed workers $5 million"])
    assert report.passed is False
    assert "Rockstar paid the dismissed workers $5 million" in report.unsupported


def test_unsupported_claim_with_a_word_no_cited_fact_states_is_kept(tmp_path):
    for accusation in ("Rockstar admits the claim", "Rockstar denies the claim and plans to appeal"):
        report = _verify_tribunal(tmp_path, unsupported=[accusation])
        assert report.passed is False, accusation
        assert accusation in report.unsupported


def test_unsupported_claim_is_kept_when_the_covering_clause_exceeds_its_facts(tmp_path):
    exceeding = {**TRIBUNAL_CLAUSE, "match": "partial", "exceeds_facts": True, "difference": "drops the hedge"}
    report = _verify_tribunal(tmp_path, clause=exceeding, unsupported=["Rockstar denies the claim"])
    assert report.passed is False
    assert "Rockstar denies the claim" in report.unsupported


def test_relative_time_word_inside_a_quoted_name_is_allowed():
    assert verify_module._relative_time_hits('the "Today Show" panel', ("today",)) == []


def test_missing_match_is_verifier_output_invalid(tmp_path):
    payload = model(clauses=[{"clause": "The console costs $499", "fact_ids": ["F1"], "exceeds_facts": False, "difference": ""}])
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "verifier_output_invalid"
    assert "missing required key 'match'" in report.error


# --- exceeds_facts decides clause support ------------------------------------


def test_exact_match_with_exceeds_facts_true_fails(tmp_path):
    clause = "The console costs $499"
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": True,
                "difference": "claims a reason the facts do not state",
            }
        ]
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_match_none_fails_even_with_exceeds_facts_false(tmp_path):
    clause = "A free skin ships with the console"
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": [],
                "match": "none",
                "exceeds_facts": False,
                "difference": "",
            }
        ]
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_hedge_dropping_clause_with_exceeds_facts_true_fails(tmp_path):
    clause = "The console is launching in 2027"
    facts = sheet(claim(value="The console is reportedly launching in 2027"))
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1"],
                "match": "paraphrase",
                "exceeds_facts": True,
                "difference": "drops the hedge reportedly",
            }
        ]
    )
    report = verify_module.verify(
        clause + ".\n",
        facts,
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_invented_reason_clause_with_exceeds_facts_true_fails(tmp_path):
    clause = "The console launches on October 13 to beat the PS5"
    facts = sheet(claim(value="The console launches on October 13"))
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1"],
                "match": "partial",
                "exceeds_facts": True,
                "difference": "adds a reason the facts do not state",
            }
        ]
    )
    report = verify_module.verify(
        clause + ".\n",
        facts,
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_wrong_number_still_fails_code_check_when_exceeds_facts_false(tmp_path):
    article = "## Price\nThe console costs $599.\n"
    payload = model(
        clauses=[
            {
                "clause": "The console costs $599",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            }
        ]
    )
    report = verify_module.verify(
        article,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "$599" in report.unmatched_numbers


def test_wrong_date_still_fails_code_check_when_exceeds_facts_false(tmp_path):
    article = "## Release\nThe console ships November 13.\n"
    payload = model(
        clauses=[
            {
                "clause": "The console ships November 13",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": False,
                "difference": "",
            }
        ]
    )
    report = verify_module.verify(
        article,
        date_sheet("October 13"),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "November 13" in report.unmatched_numbers


def test_non_boolean_exceeds_facts_is_verifier_output_invalid(tmp_path):
    payload = model(
        clauses=[
            {
                "clause": "The console costs $499",
                "fact_ids": ["F1"],
                "match": "exact",
                "exceeds_facts": "no",
                "difference": "",
            }
        ]
    )
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "verifier_output_invalid"
    assert "exceeds_facts" in report.error


def test_live_clause_without_exceeds_facts_is_verifier_output_invalid(tmp_path):
    # A live reply that omits the key has not answered the question that decides
    # whether a clause passes, so the whole reply is invalid rather than a pass.
    payload = model(
        clauses=[
            {
                "clause": "The console costs $499",
                "fact_ids": ["F1"],
                "match": "partial",
                "difference": "",
            }
        ]
    )
    assert "exceeds_facts" not in payload["clauses"][0]
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "verifier_output_invalid"
    assert "missing required key 'exceeds_facts'" in report.error


def test_omitted_exceeds_facts_is_handled_like_any_other_invalid_output(tmp_path):
    # Same handling/retry policy as a malformed reply: a hard
    # verifier_output_invalid, never a skip and never a pass.
    missing = model(
        clauses=[
            {
                "clause": "The console costs $499",
                "fact_ids": ["F1"],
                "match": "exact",
                "difference": "",
            }
        ]
    )
    reports = [
        verify_module.verify(
            ARTICLE,
            sheet(),
            run_state=providers.RunState(),
            generate=make_generate(payload),
            report_dir=tmp_path,
            verify_config=config(),
        )
        for payload in (missing, "no json here")
    ]
    missing_report, malformed_report = reports
    assert missing_report.failure_reason == "verifier_output_invalid"
    assert malformed_report.failure_reason == "verifier_output_invalid"
    assert missing_report.passed is False
    assert malformed_report.passed is False


def test_live_clause_with_exceeds_facts_false_passes(tmp_path):
    payload = model()  # default clause: match exact, exceeds_facts False
    assert payload["clauses"][0]["exceeds_facts"] is False
    report = verify_module.verify(
        ARTICLE,
        sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True
    assert report.failure_reason is None


def test_exceeds_facts_default_is_filled_only_for_stored_reports():
    payload = {"clauses": [{"clause": "x", "fact_ids": [], "match": "exact", "difference": ""}]}
    live = verify_module._with_clause_defaults(payload)
    assert "exceeds_facts" not in live["clauses"][0], "live output must not gain the key"
    stored = verify_module._with_clause_defaults(payload, stored=True)
    assert stored["clauses"][0]["exceeds_facts"] is False


def test_old_verify_report_without_exceeds_facts_falls_back_to_previous_rule(tmp_path):
    old = {
        "id": "old-1",
        "passed": False,
        "model_sentences": [
            {
                "clause": "an unexpected fighting style",
                "fact_ids": ["F1", "F2"],
                "match": "partial",
                "difference": "the sheet keeps the two ideas separate",
            },
            {
                "clause": "The console costs $499",
                "fact_ids": ["F1"],
                "match": "exact",
                "difference": "",
            },
        ],
    }
    path = tmp_path / "verify-old-1.json"
    path.write_text(json.dumps(old), encoding="utf-8")
    data = json.loads(path.read_text(encoding="utf-8"))
    partial, exact = data["model_sentences"]
    assert "exceeds_facts" not in partial
    assert verify_module._clause_supported(partial) is False
    assert verify_module._clause_supported(exact) is True


# --- Tōkon regressions -------------------------------------------------------


def tokon_dlc_sheet():
    return {
        "id": "tokon-dlc",
        "generated_at": "2026-10-09T12:00:00+00:00",
        "sources": [
            {
                "source_name": "Famitsu",
                "link": "https://famitsu.example/tokon",
                "tier": 1,
                "owner": "kadokawa",
                "region": "jp",
            }
        ],
        "claims": [
            {
                "claim": "Phoenix Cyclops was added as DLC rather than a day-one fighter",
                "value": "Phoenix Cyclops was added as DLC rather than a day-one fighter",
                "source_url": "https://famitsu.example/tokon",
                "confidence": 0.9,
                "kind": "confirmed",
            }
        ],
    }


def test_tokon_invented_reason_clause_still_fails(tmp_path):
    clause = (
        "Phoenix Cyclops was added as DLC rather than a day-one fighter "
        "to satisfy fan demand"
    )
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": ["F1"],
                "match": "partial",
                "exceeds_facts": True,
                "difference": "adds a motive, fan demand, the facts do not state",
            }
        ]
    )
    report = verify_module.verify(
        clause + ".\n",
        tokon_dlc_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert clause in report.unsupported


def test_tokon_wrong_number_clause_still_fails(tmp_path):
    clause = "The Year 1 DLC roster adds 12 fighters"
    payload = model(
        clauses=[
            {
                "clause": clause,
                "fact_ids": [],
                "match": "none",
                "exceeds_facts": True,
                "difference": "the sheet states no fighter count",
            }
        ]
    )
    report = verify_module.verify(
        clause + ".\n",
        tokon_dlc_sheet(),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert "12" in report.unmatched_numbers


# --- company performance claims (deterministic) ------------------------------


def _performance_sheet(value):
    return sheet(claim(value=value))


def test_unattributed_performance_claim_is_unsupported(tmp_path):
    sentence = "The launcher starts 46 percent faster than Steam."
    payload = model(
        clauses=[{"clause": sentence, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        f"## Performance\n{sentence}\n",
        _performance_sheet("46 percent faster than Steam"),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert sentence in report.unsupported


def test_attributed_performance_claim_passes(tmp_path):
    sentence = "Epic says the launcher starts 46 percent faster than Steam."
    payload = model(
        clauses=[{"clause": sentence, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        f"## Performance\n{sentence}\n",
        _performance_sheet(sentence),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True
    assert report.unsupported == []


def test_company_claim_check_accepts_lead_and_verb_attributions():
    cfg = config()
    assert verify_module._company_claim_check(
        "According to Digital Foundry, the game runs 30 percent faster.", cfg
    ) == []
    assert verify_module._company_claim_check(
        "Digital Foundry measured 12 percent higher frame rates.", cfg
    ) == []
    assert verify_module._company_claim_check(
        "The game runs 30 percent faster.", cfg
    ) == ["The game runs 30 percent faster."]


def test_plain_numbers_are_not_company_claims(tmp_path):
    sentence = "The game costs $30 and launches on 2 November 2026."
    payload = model(
        clauses=[{"clause": sentence, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    )
    report = verify_module.verify(
        f"## Release\n{sentence}\n",
        _performance_sheet(sentence),
        run_state=providers.RunState(),
        generate=make_generate(payload),
        report_dir=tmp_path,
        verify_config=config(),
    )
    assert report.passed is True
    assert report.unsupported == []


@pytest.mark.parametrize(
    "sentence",
    [
        "The launcher starts 46 percent faster than Steam.",
        "The patch is 12 GB, up to 20 percent smaller than before.",
        "Frame rates are 12 percent higher.",
        "The mode runs at 2x the frame rate.",
    ],
)
def test_number_near_a_comparison_term_is_flagged(sentence):
    cfg = config()
    assert verify_module._company_claim_check(f"## Performance\n{sentence}\n", cfg) == [sentence]


@pytest.mark.parametrize(
    "sentence",
    [
        "Epic says the launcher starts 46 percent faster than Steam.",
        "Tom's Hardware measured 12 percent higher frame rates.",
    ],
)
def test_attributed_numeric_performance_claims_pass(sentence):
    cfg = config()
    assert verify_module._company_claim_check(f"## Performance\n{sentence}\n", cfg) == []


@pytest.mark.parametrize(
    "sentence",
    [
        "Prices start at $30, up to $100 for the Ultimate Edition.",
        "The game has more than 500 achievements, the most in the series.",
        "A record 131,388 players were online.",
        "Tickets cost up to $200.",
        "The best-selling entry sold 5 million copies.",
        "The PC version arrives in the first quarter of 2027.",
        "Steam recorded a peak of 131,388 concurrent players, according to SteamDB.",
    ],
)
def test_bare_numbers_and_qualifiers_are_not_performance_claims(sentence):
    cfg = config()
    assert verify_module._company_claim_check(f"## Notes\n{sentence}\n", cfg) == []


def test_number_far_from_a_comparison_term_is_not_flagged():
    cfg = config()
    sentence = "The update improves stability and, three paragraphs later, adds 12 missions."
    assert verify_module._company_claim_check(f"## Patch\n{sentence}\n", cfg) == []


def test_comparison_than_with_a_number_is_flagged():
    cfg = config()
    sentence = "The new build is smaller than the previous release by some margin, at 12 GB."
    assert verify_module._company_claim_check(f"## Build\n{sentence}\n", cfg) == [sentence]


def test_verifier_instruction_rejects_attributing_silence_to_the_silent_party():
    instruction = verify_module.SYSTEM_INSTRUCTION
    assert "silence" in instruction
    assert "exceeds_facts" in instruction
    assert "never credit the silent party with saying it" in instruction


# --- a merged fact keeps its company origin; the quoted person is in evidence --


def merged_statement_sheet(*facts_specs):
    """Facts shaped like a merged sheet: origin is the company, no top-level speaker.

    Each spec is (claim text, origin, [(speaker, speaker_type, ok), ...]).
    """
    claims = []
    for text, origin, evidence in facts_specs:
        claims.append({
            "claim": text,
            "value": text,
            "source_urls": ["https://techpowerup.example/fisher"],
            "confidence": 0.9,
            "kind": "statement",
            "origin": origin,
            "affiliation": "",
            "versions": [],
            "evidence": [
                {"speaker": name, "speaker_type": kind, "ok": ok, "reason": ""}
                for name, kind, ok in evidence
            ],
        })
    return {"id": "story-1", "claims": claims}


CNA_CLAUSE = "Fisher told CNA that the supply crunch is a global problem affecting the whole industry"
CNA_CLAIM = "Jeff Fisher told CNA that the supply crunch is a global problem affecting the whole industry"


def test_statement_fact_with_a_company_origin_accepts_the_person_its_evidence_names(tmp_path):
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True)]))
    report = run_statement_check(tmp_path, CNA_CLAUSE + ".\n", CNA_CLAUSE, sheet)

    assert report.passed is True
    assert report.unsupported == []
    assert not any("speaker named in sentence" in note for note in report.notes)


def test_statement_fact_with_a_company_origin_still_accepts_the_company(tmp_path):
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True)]))
    clause = "Nvidia said the supply crunch is a global problem affecting the whole industry"
    report = run_statement_check(tmp_path, clause + ".\n", clause, sheet)

    assert report.passed is True


def test_statement_fact_rejects_a_different_person(tmp_path):
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True)]))
    clause = "Huang told CNA that the supply crunch is a global problem affecting the whole industry"
    report = run_statement_check(tmp_path, clause + ".\n", clause, sheet)

    assert report.passed is False
    assert clause in report.unsupported


def test_an_evidence_speaker_that_failed_verification_is_not_credited(tmp_path):
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", False)]))
    report = run_statement_check(tmp_path, CNA_CLAUSE + ".\n", CNA_CLAUSE, sheet)

    assert report.passed is False
    assert CNA_CLAUSE in report.unsupported


@pytest.mark.parametrize("speaker_type", ["outlet", "anonymous", "none"])
def test_an_outlet_or_anonymous_evidence_speaker_is_not_credited(tmp_path, speaker_type):
    # The clause names the speaker in full, so only the speaker's type can
    # keep it from being credited.
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("TechPowerUp News", speaker_type, True)]))
    clause = "TechPowerUp News said the supply crunch is a global problem affecting the whole industry"
    report = run_statement_check(tmp_path, clause + ".\n", clause, sheet)

    assert report.passed is False
    assert clause in report.unsupported


def test_a_person_evidence_speaker_is_credited_by_full_name_in_the_same_shape(tmp_path):
    # The control for the test above: the same clause shape passes for a person.
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("TechPowerUp News", "person", True)]))
    clause = "TechPowerUp News said the supply crunch is a global problem affecting the whole industry"
    report = run_statement_check(tmp_path, clause + ".\n", clause, sheet)

    assert report.passed is True


def test_a_surname_shared_by_two_evidence_speakers_credits_neither_by_surname(tmp_path):
    sheet = merged_statement_sheet(
        (CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True)]),
        ("Anna Fisher said the delay is short", "acme", [("Anna Fisher", "person", True)]),
    )
    report = run_statement_check(tmp_path, CNA_CLAUSE + ".\n", CNA_CLAUSE, sheet)

    assert report.passed is False
    assert CNA_CLAUSE in report.unsupported


def test_the_full_name_still_credits_a_person_who_shares_a_surname(tmp_path):
    sheet = merged_statement_sheet(
        (CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True)]),
        ("Anna Fisher said the delay is short", "acme", [("Anna Fisher", "person", True)]),
    )
    clause = CNA_CLAUSE.replace("Fisher told", "Jeff Fisher told")
    report = run_statement_check(tmp_path, clause + ".\n", clause, sheet)

    assert report.passed is True


def test_the_facts_shown_to_the_model_list_a_statement_facts_speaker():
    sheet = merged_statement_sheet(
        (CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True), ("Jeff Fisher", "person", True)]),
        ("Nvidia said production continues", "nvidia", [("Nvidia", "organization", True)]),
    )
    shown = verify_module._numbered_facts(sheet).splitlines()

    assert shown[0].endswith("[kind statement; origin nvidia; speaker Jeff Fisher]")
    # A speaker that is already the fact's origin is not listed twice.
    assert shown[1].endswith("[kind statement; origin nvidia]")


def test_only_statement_facts_list_a_speaker_to_the_model():
    sheet = merged_statement_sheet((CNA_CLAIM, "nvidia", [("Jeff Fisher", "person", True)]))
    sheet["claims"][0]["kind"] = "reported"

    assert "speaker" not in verify_module._numbered_facts(sheet)


def test_the_prompt_tells_the_model_where_a_facts_speaker_is_listed():
    assert "listed speaker" in verify_module.SYSTEM_INSTRUCTION


# --- scaled numbers ("30m" == "30 million") ------------------------------------


@pytest.mark.parametrize(
    "article, source",
    [
        ("It has sold 30 million copies.", "It has sold 30m copies"),
        ("It sold 1 million copies before launch.", "It sold one million copies pre-launch"),
        ("It sold 1 million copies before launch.", "It sold over 1m copies before release"),
        ("The deal is worth $2.5 billion.", "The deal is worth $2.5bn"),
        ("The studio raised $30m.", "The studio raised $30 million"),
        ("Revenue hit 4.5bn.", "Revenue hit 4.5 billion"),
    ],
)
def test_scaled_numbers_match_across_forms(article, source):
    result = verify_module.code_check(article, sheet(claim(value=source)), config())
    assert result["ok"] is True, result["unmatched"]


def test_scale_is_part_of_the_value():
    result = verify_module.code_check(
        "It has sold 30 million copies.", sheet(claim(value="It has sold 30 copies")), config()
    )
    assert result["ok"] is False
    assert "30 million" in result["unmatched"]


def test_scale_suffixes_do_not_swallow_units_or_words():
    tokens = [
        value["token"]
        for value in verify_module.extract_values(
            "A 30mb patch, 30 ms latency, 100mm fans, one of the best", config()
        )
    ]
    assert tokens == ["30mb", "30ms", "100mm"]


# --- unmatched detail (alert context) -------------------------------------------


def test_code_check_reports_the_sentence_of_an_unmatched_number():
    article = "The console launches soon. It sold 30 million copies. Fans cheered."
    result = verify_module.code_check(article, sheet(claim(value="It sold 3m copies")), config())
    assert result["unmatched_detail"] == [
        {"raw": "30 million", "sentence": "It sold 30 million copies."}
    ]


def test_unmatched_detail_lists_each_value_once():
    article = "It sold 30 million copies. Yes, 30 million copies."
    result = verify_module.code_check(article, sheet(), config())
    assert [item["raw"] for item in result["unmatched_detail"]] == ["30 million"]


def test_describe_unmatched_shows_the_value_and_its_text():
    line = verify_module.describe_unmatched({"raw": "30", "sentence": "It sold 30 copies."})
    assert line == 'number "30" not in the facts: "It sold 30 copies."'


def test_describe_unmatched_trims_long_sentences_around_the_value():
    sentence = "a" * 200 + " sold 30 copies " + "b" * 200
    line = verify_module.describe_unmatched({"raw": "30", "sentence": sentence}, width=60)
    assert "sold 30 copies" in line
    assert line.count("…") == 2
    assert len(line) < 120


# --- the same quote carried by two outlets ----------------------------------------

STRATTON_SENTENCE = (
    "Marty Stratton said there was a deliberate effort to keep the studio viable after the layoffs."
)
STRATTON_CLAUSE = "there was a deliberate effort to keep the studio viable after the layoffs"


def two_copy_quote_sheet(*, person_affiliation="id Software"):
    """One quote from two outlets: PC Gamer's copy names Stratton, Kotaku's only id Software."""
    quote = "there was a very deliberate effort to make sure that we were incredibly viable"
    return {
        "id": "two-copies",
        "generated_at": "2026-11-01T12:00:00+00:00",
        "sources": [
            {"source_name": "PC Gamer", "link": "https://pcgamer.example/id", "tier": 2},
            {"source_name": "Kotaku", "link": "https://kotaku.example/id", "tier": 2},
        ],
        "claims": [
            {
                "claim": "Deliberate effort to keep the studio viable",
                "value": quote,
                "source_urls": ["https://pcgamer.example/id"],
                "kind": "statement",
                "origin": "Marty Stratton",
                "affiliation": person_affiliation,
                "evidence": [{
                    "source_url": "https://pcgamer.example/id", "speaker": "Marty Stratton",
                    "speaker_type": "person", "quote": quote, "ok": True,
                }],
            },
            {
                "claim": "Stratton on the studio's viability",
                "value": quote,
                "source_urls": ["https://kotaku.example/id"],
                "kind": "statement",
                "origin": "unstated",
                "affiliation": "id Software",
                "evidence": [{
                    "source_url": "https://kotaku.example/id", "speaker": "Marty Stratton",
                    "speaker_type": "person", "quote": quote, "ok": False,
                    "reason": "no attribution cue",
                }],
            },
        ],
    }


def run_two_copy_check(tmp_path, facts):
    payload = model(clauses=[{
        "clause": STRATTON_CLAUSE, "fact_ids": ["F1", "F2"], "match": "paraphrase",
        "exceeds_facts": False, "difference": "",
    }])
    return verify_module.verify(
        STRATTON_SENTENCE + "\n", facts, run_state=providers.RunState(),
        generate=make_generate(payload), report_dir=tmp_path, verify_config=config(),
    )


def test_quote_from_two_outlets_passes_when_the_person_is_named(tmp_path):
    report = run_two_copy_check(tmp_path, two_copy_quote_sheet())
    assert report.passed is True, report.unsupported


def test_organization_only_copy_still_needs_a_link_to_the_named_person(tmp_path):
    # Without "id Software" among Stratton's own speakers, nothing ties him to
    # the organization the second copy names, so the clause stays unsupported.
    report = run_two_copy_check(tmp_path, two_copy_quote_sheet(person_affiliation=""))
    assert report.passed is False
    assert STRATTON_CLAUSE in report.unsupported


# --- outlet names in the body ------------------------------------------------------------


def outlets_sheet():
    return {
        "id": "outlets",
        "generated_at": "2026-11-02T12:00:00+00:00",
        "sources": [
            {"source_name": "Polygon", "link": "https://polygon.example/pbz", "tier": 2},
            {"source_name": "Eurogamer", "link": "https://eurogamer.example/pbz", "tier": 2},
        ],
        "claims": [
            {
                "claim": "Concurrent players at launch",
                "value": "attracted over 431,000 concurrent players at launch",
                "source_urls": ["https://eurogamer.example/pbz"],
                "kind": "reported",
            },
        ],
    }


@pytest.mark.parametrize("sentence, outlets", [
    ("Eurogamer reports that the game attracted over 431,000 concurrent players.", ["Eurogamer"]),
    ("According to Polygon, the studio is hiring.", ["Polygon"]),
    ("Polygon and Eurogamer reported on the launch.", ["Polygon", "Eurogamer"]),
    ("The studio is hiring, Polygon's report says.", ["Polygon"]),
])
def test_a_sentence_naming_an_outlet_is_flagged_with_a_reason(sentence, outlets):
    flagged = verify_module.outlet_mention_check(sentence + "\n", outlets_sheet())
    assert [item["clause"] for item in flagged] == [sentence]
    reason = flagged[0]["reason"]
    for outlet in outlets:
        assert repr(outlet) in reason
    assert "state the fact directly with no outlet name" in reason
    assert "outlets belong only in the front matter sources" in reason
    assert "delete the sentence if it only says what an outlet covered" in reason


@pytest.mark.parametrize("article", [
    "The game attracted over 431,000 concurrent players on Steam at launch.\n",
    "## Polygon and Eurogamer coverage\n",
    "The renderer draws twice as many polygon edges.\n",
    "- [Polygon](https://polygon.example/pbz)\n",
])
def test_text_without_an_outlet_name_is_not_flagged_by_the_verifier(article):
    assert verify_module.outlet_mention_check(article, outlets_sheet()) == []


def test_the_front_matter_sources_are_not_checked_as_body_text():
    article = (
        "---\ntitle: Launch news\nsources:\n  - name: Polygon\n    url: https://polygon.example/pbz\n"
        "  - name: Eurogamer\n    url: https://eurogamer.example/pbz\n---\n"
        "The game attracted over 431,000 concurrent players.\n"
    )
    assert verify_module.outlet_mention_check(article, outlets_sheet()) == []


def test_verify_rejects_an_outlet_named_in_the_body_the_model_passed(tmp_path):
    named = "Polygon reports that the game attracted over 431,000 concurrent players."
    clean = "The studio thanked players for the launch."
    clauses = [
        {"clause": "the game attracted over 431,000 concurrent players", "fact_ids": ["F1"],
         "match": "exact", "exceeds_facts": False, "difference": ""},
        {"clause": "the studio thanked players for the launch", "fact_ids": ["F1"],
         "match": "paraphrase", "exceeds_facts": False, "difference": ""},
    ]
    report = verify_module.verify(
        f"{named} {clean}\n", outlets_sheet(), run_state=providers.RunState(),
        generate=make_generate(model(clauses=clauses)), report_dir=tmp_path, verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected"
    assert report.unsupported == [named]
    reasons = {item["clause"]: item.get("reason") for item in report.unsupported_detail}
    assert "names the outlet 'Polygon'" in reasons[named]


def test_the_models_copy_of_an_outlet_flagged_clause_is_replaced_by_the_code_reason(tmp_path):
    named = "Polygon and Eurogamer reported on the launch."
    payload = model(
        clauses=[{"clause": "reported on the launch", "fact_ids": ["F1"], "match": "paraphrase",
                  "exceeds_facts": False, "difference": ""}],
        unsupported=["Polygon and Eurogamer reported on the launch"],
    )
    report = verify_module.verify(
        named + "\n", outlets_sheet(), run_state=providers.RunState(),
        generate=make_generate(payload), report_dir=tmp_path, verify_config=config(),
    )
    assert report.passed is False
    assert report.unsupported == [named]
    assert [item.get("reason") for item in report.unsupported_detail if item["clause"] == named][0]


def test_an_article_in_the_sites_own_voice_still_passes(tmp_path):
    sentence = "The game attracted over 431,000 concurrent players on Steam at launch."
    clauses = [{"clause": "the game attracted over 431,000 concurrent players on Steam at launch",
                "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}]
    report = verify_module.verify(
        sentence + "\n", outlets_sheet(), run_state=providers.RunState(),
        generate=make_generate(model(clauses=clauses)), report_dir=tmp_path, verify_config=config(),
    )
    assert report.passed is True, report.unsupported


def test_every_sentence_that_names_an_outlet_is_flagged_once():
    article = (
        "Eurogamer reports that the game attracted over 431,000 players. The studio thanked players. "
        "According to Polygon, the studio is hiring.\n"
    )
    flagged = verify_module.outlet_mention_check(article, outlets_sheet())
    assert [item["clause"] for item in flagged] == [
        "Eurogamer reports that the game attracted over 431,000 players.",
        "According to Polygon, the studio is hiring.",
    ]


# --- source wording copied into the article ---------------------------------------------------

COPIED = "the studio said the new console will launch in march with a price of 449 dollars and two colour options for early buyers"


def test_a_copied_sentence_is_flagged_with_a_rewrite_reason():
    article = f"Sony confirmed it today.\n\n{COPIED.capitalize()}.\n"
    [item] = verify_module.overlap_check(article, [COPIED])
    assert item["clause"] == f"{COPIED.capitalize()}."
    assert "rewrite it in your own words" in item["reason"] and "8 or more words" in item["reason"]


def test_copying_is_not_flagged_without_source_text_or_in_the_front_matter():
    assert verify_module.overlap_check(f"{COPIED}.\n", None) == []
    assert verify_module.overlap_check(f"{COPIED}.\n", []) == []
    article = f"---\ndescription: {COPIED}\n---\nA different sentence with entirely new words about nothing in particular here.\n"
    assert verify_module.overlap_check(article, [COPIED]) == []


def test_verify_rejects_a_copied_sentence_the_model_passed(tmp_path):
    copied = f"{COPIED.capitalize()}."
    payload = model(clauses=[{"clause": COPIED, "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}])
    report = verify_module.verify(
        copied + "\n", outlets_sheet(), run_state=providers.RunState(), generate=make_generate(payload),
        report_dir=tmp_path, verify_config=config(), source_texts=[COPIED],
    )
    assert report.passed is False and report.unsupported == [copied]
    assert "rewrite it in your own words" in [d["reason"] for d in report.unsupported_detail if d["clause"] == copied][0]


# --- repeated facts and restated sentences ------------------------------------------------------

REPEATED = (
    "The update arrived on November 5, 2026. It adds New Game Plus and a new difficulty option.\n\n"
    "Players get it free as of November 5, 2026. The free update is live on PlayStation 5 and Xbox Series X today.\n\n"
    "Servers went live on November 5, 2026 worldwide. The update is live on PlayStation 5 and Xbox Series X today.\n"
)


def test_a_third_mention_of_a_date_and_a_restated_sentence_are_flagged_for_the_repair():
    issues = verify_module.repetition_check(REPEATED)
    by_clause = {item["clause"]: item["reason"] for item in issues}
    assert "November 5, 2026" in by_clause["Servers went live on November 5, 2026 worldwide."]
    assert "delete this sentence" in by_clause["Servers went live on November 5, 2026 worldwide."]
    assert by_clause["The update is live on PlayStation 5 and Xbox Series X today."] == verify_module.NEAR_DUPLICATE_REASON
    assert "The update arrived on November 5, 2026." not in by_clause


def test_clean_text_has_no_repetition_flags():
    assert verify_module.repetition_check("One thing happened on May 2. A very different thing followed on June 9.\n") == []


def test_a_product_number_in_the_front_matter_is_not_a_repeated_fact():
    article = "---\ntitle: GeForce RTX 5090 launches\nentities:\n  - GeForce RTX 5090\n---\nThe RTX 5090 ships soon. The RTX 5090 costs more. The RTX 5090 runs hot.\n"
    assert verify_module.repetition_check(article) == []


def test_verify_rejects_repetition_the_model_passed_so_the_repair_can_cut_it(tmp_path):
    payload = model(clauses=[{"clause": "x", "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""}])
    report = verify_module.verify(
        REPEATED, outlets_sheet(), run_state=providers.RunState(), generate=make_generate(payload),
        report_dir=tmp_path, verify_config=config(),
    )
    assert report.passed is False
    assert "Servers went live on November 5, 2026 worldwide." in report.unsupported


# --- the reason a clause was flagged travels with it ----------------------------------------------------------------------


def verify_with(tmp_path, payload):
    return verify_module.verify(
        ARTICLE, sheet(), run_state=providers.RunState(), generate=make_generate(payload), report_dir=tmp_path, verify_config=config(),
    )


def test_every_separate_flag_list_gives_its_clause_a_reason_and_a_category(tmp_path):
    payload = model(
        rumors=["A sequel is coming"], regional=["It costs 10 euros in France"], costs=["Players receive a $5 fee"],
        labels=["A mid-tier card"], categories=["It is an extraction shooter"],
    )
    by_clause = {item["clause"]: item for item in verify_with(tmp_path, payload).unsupported_detail}
    expected = {
        "A sequel is coming": "rumors_stated_as_fact", "It costs 10 euros in France": "unsupported_regional",
        "Players receive a $5 fee": "costs_described_as_received", "A mid-tier card": "invented_labels",
        "It is an extraction shooter": "category_claims",
    }
    assert set(by_clause) == set(expected)
    for clause, category in expected.items():
        assert by_clause[clause]["category"] == category and by_clause[clause]["reason"] == verify_module.LIST_FLAG_REASONS[category]


def test_the_rumor_reason_says_it_is_a_rumor_and_tells_the_repair_to_delete():
    reason = verify_module.LIST_FLAG_REASONS["rumors_stated_as_fact"]
    assert "rumor" in reason and "delete the sentence" in reason and "unless the rumor is what the article is about" in reason


def test_a_plain_unsupported_claim_gets_no_extra_detail(tmp_path):
    report = verify_with(tmp_path, model(unsupported=["The card ships next month"]))
    assert report.unsupported == ["The card ships next month"] and report.unsupported_detail == []
    assert set(verify_module.LIST_FLAG_REASONS) == {"rumors_stated_as_fact", "unsupported_regional", "costs_described_as_received", "invented_labels", "category_claims"}


def test_a_clause_failed_one_by_one_and_listed_as_a_rumor_gets_the_reason_added_to_its_one_entry(tmp_path):
    clause = "A sequel is coming"
    failing = [{"clause": clause, "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"}]
    report = verify_with(tmp_path, model(clauses=failing, rumors=[clause]))
    entries = [item for item in report.unsupported_detail if item["clause"] == clause]
    assert len(entries) == 1 and entries[0]["category"] == "rumors_stated_as_fact" and "sentence" in entries[0]
    assert report.unsupported.count(clause) == 1


def test_a_code_checks_own_reason_is_kept_and_a_clause_is_not_listed_twice():
    existing = [{"clause": "Polygon reported it.", "reason": "only says which outlets covered it"}]
    details = verify_module._list_flag_details({"rumors_stated_as_fact": ["polygon reported it", "Another rumor"]}, existing)
    assert existing[0]["reason"] == "only says which outlets covered it" and "category" not in existing[0]
    assert [item["clause"] for item in details] == ["Another rumor"]
    twice = verify_module._list_flag_details({"rumors_stated_as_fact": ["Same one"], "invented_labels": ["same one."]}, [])
    assert len(twice) == 1 and twice[0]["category"] == "rumors_stated_as_fact"


def test_the_reasons_are_written_to_the_report_file(tmp_path):
    report = verify_with(tmp_path, model(rumors=["A sequel is coming"]))
    saved = json.loads((tmp_path / f"verify-{report.id}.json").read_text(encoding="utf-8"))
    assert saved["unsupported_detail"][0]["category"] == "rumors_stated_as_fact"


def test_a_passing_article_has_no_flag_details(tmp_path):
    assert verify_with(tmp_path, model()).unsupported_detail == []



# --- a truncated first verifier falls back; the second verifier's verdict counts --


def _chain_generate(second_reply):
    """The real providers.generate: Groq truncates, Claude (another family) answers."""
    import functools

    class Fake(providers.Provider):
        def __init__(self, name, results):
            self.name, self.env_key, self.results, self.calls = name, f"{name.upper()}_KEY", list(results), []

        def complete(self, model, prompt, *, api_key, json_schema=None, options=None, transport=None):
            self.calls.append(prompt)
            item = self.results.pop(0)
            return item if isinstance(item, providers.Completion) else providers.Completion(text=item, finish_reason="stop")

    groq = Fake("groq", [providers.Completion(text='{"clauses": [', finish_reason="length")])
    claude = Fake("claude", [second_reply])
    cfg = {
        "roles": {"verifier": [
            {"provider": "groq", "model": "oss", "family": "openai"},
            {"provider": "claude", "model": "haiku", "family": "anthropic"},
        ]},
        "retry": {"max_attempts": 1, "base_delay_seconds": 1, "max_delay_seconds": 30, "length_retries": 0},
    }
    run_state = providers.RunState()
    run_state.record(providers.Generation("writer", "gemini", "flash", "google", "DRAFT"))
    generate = functools.partial(
        providers.generate, config=cfg, providers={"groq": groq, "claude": claude},
        env={"GROQ_KEY": "k", "CLAUDE_KEY": "k"}, sleep=lambda _d: None,
    )
    return generate, run_state, claude


def test_truncated_first_verifier_then_valid_approval_passes(tmp_path):
    generate, run_state, claude = _chain_generate(json.dumps(model()))
    report = verify_module.verify(
        ARTICLE, sheet(), run_state=run_state, generate=generate,
        report_dir=tmp_path, verify_config=config(),
    )
    assert report.passed is True
    assert report.failure_reason is None
    assert len(claude.calls) == 1


def test_truncated_first_verifier_then_valid_rejection_is_article_rejected(tmp_path):
    payload = model(
        clauses=[
            {"clause": "The console costs $499", "fact_ids": ["F1"], "match": "exact", "exceeds_facts": False, "difference": ""},
            {"clause": "Free games forever", "fact_ids": [], "match": "none", "exceeds_facts": False, "difference": "not in the sheet"},
        ]
    )
    generate, run_state, _claude = _chain_generate(json.dumps(payload))
    report = verify_module.verify(
        "## Price\nThe console costs $499. Free games forever.\n", sheet(), run_state=run_state,
        generate=generate, report_dir=tmp_path, verify_config=config(),
    )
    assert report.passed is False
    assert report.failure_reason == "article_rejected", "a complete rejection is still a real article failure"


def test_truncated_first_verifier_then_malformed_reply_is_still_verifier_output_invalid(tmp_path):
    # Complete but malformed output keeps its existing classification.
    generate, run_state, _claude = _chain_generate("no json here")
    report = verify_module.verify(
        ARTICLE, sheet(), run_state=run_state, generate=generate,
        report_dir=tmp_path, verify_config=config(),
    )
    assert report.failure_reason == "verifier_output_invalid"


def test_a_between_and_date_range_is_two_dates():
    # 2026-12-18: "between November 17 and 28" read "28" as a bare number and rejected a correct
    # article whose facts said "from November 17 to 28".
    def tokens(text):
        return [value["token"] for value in verify_module._extract_from_line(text, "")]

    assert tokens("the first three run between November 17 and 28.") == ["D:11-17", "D:11-28"]
    assert tokens("between 17 and 28 November") == ["D:11-17", "D:11-28"]
    assert tokens("from November 17 through 28") == ["D:11-17", "D:11-28"]
    # without "between", "and" joins a date and a separate number
    assert tokens("November 17 and 28 teams joined") == ["D:11-17", "28"]
    config = verify_module.load_verify_config()
    facts = {"claims": [{"claim": "BLAST has split the Major into four phases, with the first three running from November 17 to 28.", "value": ""}]}
    article = "---\ntitle: x\n---\nThe Major is divided into four phases, and the first three run between November 17 and 28.\n"
    assert verify_module.code_check(article, facts, config)["unmatched"] == []


def test_write_report_keeps_the_first_pass_beside_the_latest(tmp_path):
    # Halo / Warcraft, 2026-12-20: the repair's re-verify overwrote the report
    # that said why the first draft was rejected.
    verify_module._write_report(tmp_path, "abc", {"passed": False, "pass": 1})
    verify_module._write_report(tmp_path, "abc", {"passed": False, "pass": 2})
    verify_module._write_report(tmp_path, "abc", {"passed": True, "pass": 3})
    first = json.loads((tmp_path / "verify-abc-first.json").read_text(encoding="utf-8"))
    latest = json.loads((tmp_path / "verify-abc.json").read_text(encoding="utf-8"))
    assert first["pass"] == 1
    assert latest["pass"] == 3



# --- false rejections of 2026-12-20..26 ------------------------------------------------


@pytest.mark.parametrize("article, value, ok", [
    ("Out on PlayStation 5.", "PC, PS5 and Xbox Series X/S", True),
    ("Out on PlayStation 5 Pro.", "PlayStation 5", True),
    ("Out on PlayStation 4.", "PC and PS5", False),
    ("Out on PlayStation 5 with 5 modes.", "PC and PS5", False),
    ("Out on PlayStation 5.", "PC and Xbox", False),
])
def test_playstation_5_and_ps5_are_one_name(article, value, ok):
    facts = {"claims": [{"claim": "Platforms", "value": value}]}
    assert verify_module.code_check(article, facts, config())["ok"] is ok


def _spoken(speaker, kind, value="We are grateful to our community"):
    return {"claim": "Quote", "value": value, "kind": "statement", "origin": speaker,
            "speaker": speaker, "speaker_type": kind, "source_url": "https://a.example/1"}


SHELL_SHEET = {"id": "shell", "claims": [
    _spoken("Cold Symmetry", "organization"), _spoken("Playstack", "organization", "Sales rose"),
    _spoken("Marty Stratton", "person"), _spoken("Hugo Martin", "person", "An idea"),
]}


@pytest.mark.parametrize("names, before, sentence, ok", [
    ({"cold symmetry"}, 'Cold Symmetry said: "It is rewarding."', 'The studio added: "We are grateful."', True),
    ({"marty stratton"}, "Marty Stratton, the head of id Software, said it was explored.", "He also said it ended.", True),
    ({"marty stratton"}, "Marty Stratton said it was explored. He said it ended.", '"We tried," he said.', True),
    # Another speaker, two speakers, the wrong kind of speaker, or no speaker just before.
    ({"cold symmetry"}, 'Playstack said: "It is rewarding."', 'The studio added: "We are grateful."', False),
    ({"cold symmetry"}, "Cold Symmetry said so after Playstack did.", 'The studio added: "We are grateful."', False),
    ({"marty stratton"}, "Marty Stratton said it was explored, unlike Hugo Martin.", "He also said it ended.", False),
    ({"cold symmetry"}, "Cold Symmetry said it was explored.", "He also said it ended.", False),
    ({"marty stratton"}, "Marty Stratton said it was explored.", "The studio added that it ended.", False),
    ({"marty stratton"}, "Marty Stratton said it was explored. The game is old.", "He also said it ended.", False),
    ({"marty stratton"}, "Marty Stratton said it was explored.\n\nThe rest is old.", "He also said it ended.", False),
    ({"marty stratton"}, "Marty Stratton said it was explored.", "It ended years ago.", False),
])
def test_a_continued_speaker_is_the_one_quoted_just_before(names, before, sentence, ok):
    body = f"{before} {sentence}"
    assert verify_module._continues_named_speaker(sentence, names, body, body.rfind(sentence), SHELL_SHEET) is ok


def test_the_studio_added_after_its_own_quote_passes_verification(tmp_path):
    clause = "We are grateful to our community"
    article = f'Playstack is the publisher.\n\nCold Symmetry said: "It is rewarding." The studio added: "{clause}."\n'
    assert run_statement_check(tmp_path, article, clause, SHELL_SHEET).passed is True


@pytest.mark.parametrize("article, clause, words", [
    ("Production of RTX 5090 has not been discontinued.", NVIDIA_CLAUSE, "name that speaker"),
    ("Nvidia said production of RTX 5090 has now not been discontinued.", NVIDIA_CLAUSE, "'now'"),
])
def test_a_code_rule_tells_the_writer_what_it_objects_to(tmp_path, article, clause, words):
    report = run_statement_check(tmp_path, article + "\n", clause)
    assert report.passed is False
    detail = next(item for item in report.unsupported_detail if item["clause"] == clause)
    assert words in detail["reason"] and "facts support it" in detail["reason"]


# --- 2026-12-28: a false rejection ------------------------------------------------------------------------------

@pytest.mark.parametrize(
    "sentence",
    [
        "The post has been viewed more than 830,000 times.",
        "The trailer was watched over 12 million times.",
    ],
)
def test_a_view_count_is_not_a_performance_claim(sentence):
    assert verify_module._company_claim_check(f"{sentence}\n", config()) == []


@pytest.mark.parametrize(
    "sentence",
    ["Levels load 3 times as fast.", "It was played 3 times faster in tests.", "The chip delivers 4 times the frame rate."],
)
def test_a_real_multiplier_is_still_flagged(sentence):
    assert verify_module._company_claim_check(f"{sentence}\n", config()) == [sentence]
