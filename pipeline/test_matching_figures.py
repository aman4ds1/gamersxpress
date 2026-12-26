"""Two outlets stating the same date, price or count confirm the central fact (PLAN.md stage 6)."""

import pytest

import facts

PCG = "https://pcgamer.example/squadron-42"
GOL = "https://gamingonlinux.example/squadron-42"
ENTITIES = ["Squadron 42"]
CENTRAL = "Squadron 42 gets a new trailer and June 2027 release date"


def source(url, name, owner, text, tier=2, title="Squadron 42 gets a release date"):
    return {"link": url, "source_name": name, "owner": owner, "tier": tier, "title": title, "text": text}


def claim(url, value, quote, *, label="Squadron 42 release date", kind="reported", speaker="",
          speaker_type="none", **evidence):
    return {
        "claim": label, "value": value, "kind": kind, "source_url": url, "quote": quote,
        "speaker": speaker, "speaker_type": speaker_type,
        "evidence": {"ok": False, "quote_found": True, "reason": "no named speaker", **evidence},
    }


def judge(first=None, second=None, *, central=None, texts=("", ""), owners=("future", "gol"), tiers=(2, 2),
          title=CENTRAL, others=()):
    first = first or claim(PCG, "June 30, 2027", "Squadron 42 has a release date of June 30, 2027.")
    second = second or claim(GOL, "It will arrive June 30th, 2027", "It will arrive June 30th, 2027.")
    central = central or claim(GOL, CENTRAL, "It finally has a release date.")
    by_url = facts._sources_by_url([
        source(PCG, "PC Gamer", owners[0], f"{first['quote']} {texts[0]}", tiers[0]),
        source(GOL, "GamingOnLinux", owners[1], f"{second['quote']} {texts[1]}", tiers[1]),
    ])
    return facts.matching_figures_confirmation(
        [central, first, second], central, by_url, title=title, entities=ENTITIES, others=others
    )


@pytest.mark.parametrize("text, expected", [
    ("Squadron 42 arrives 30th June 2027", {"2027-06-30"}),
    ("June 30th, 2027", {"2027-06-30"}),
    ("set for June 2027, on June 30, 2027", {"2027-06-30"}),
    ("one million copies", {"1000000"}),
    ("1,000,000 copies", {"1000000"}),
    ("$69.99 or \u00a359", {"$69.99", "\u00a359"}),
    ("38,000 Doctors", {"38000"}),
    ("GTA 6 and Squadron 42 in 2027", set()),
    ("it may 10 times over", set()),
])
def test_specific_figures(text, expected):
    assert facts._specific_figures(text) == expected


def test_two_owners_with_the_same_date_confirm():
    assert judge() == {"figures": ["2027-06-30"], "outlets": ["PC Gamer", "GamingOnLinux"]}


def test_different_dates_do_not_confirm():
    assert judge(second=claim(GOL, "It arrives June 29, 2027", "It arrives June 29, 2027.")) is None


def test_a_month_does_not_match_a_day():
    assert judge(second=claim(GOL, "It arrives in June 2027", "It arrives in June 2027.")) is None


def test_one_owner_with_two_sites_does_not_confirm():
    assert judge(owners=("future", "future")) is None


def test_a_tier_3_page_does_not_confirm():
    assert judge(tiers=(2, 3)) is None


@pytest.mark.parametrize("quote", [
    "Squadron 42 reportedly has a release date of June 30, 2027.",
    "A leak says Squadron 42 arrives June 30, 2027.",
    "Squadron 42 arrives June 30, 2027, it seems.",
    "Squadron 42 could arrive June 30, 2027.",
    "According to a store page, Squadron 42 arrives June 30, 2027.",
    "Squadron 42 arrives June 30, 2027, as reported by a fan site.",
])
def test_rumor_or_relayed_wording_does_not_confirm(quote):
    assert judge(first=claim(PCG, "June 30, 2027", quote)) is None


@pytest.mark.parametrize("texts", [
    ("GamingOnLinux has more.", ""),
    ("", "PC Gamer spoke to the team."),
    ("Bloomberg broke the news.", "Read the Bloomberg story."),
])
def test_outlets_that_share_a_report_do_not_confirm(texts):
    assert judge(texts=texts) is None


def test_an_outlet_naming_itself_is_not_a_relay():
    assert judge(texts=("Follow PC Gamer.", ""))


@pytest.mark.parametrize("speaker, speaker_type, allowed", [
    ("Cloud Imperium Games", "organization", True),
    ("Squadron 42", "organization", True),
    ("Circana", "organization", False),
    ("Mat Piscatella", "person", False),
    ("Some Leaker", "organization", False),
])
def test_only_a_company_or_no_speaker_counts(speaker, speaker_type, allowed):
    first = claim(PCG, "June 30, 2027", "Squadron 42 has a release date of June 30, 2027.",
                  speaker=speaker, speaker_type=speaker_type)
    assert bool(judge(first=first)) is allowed


@pytest.mark.parametrize("kind", ["rumor", "opinion", "estimate", "statement"])
def test_only_plain_reports_count(kind):
    first = claim(PCG, "June 30, 2027", "Squadron 42 has a release date of June 30, 2027.", kind=kind)
    assert judge(first=first) is None


def test_a_figure_beside_the_claim_is_not_the_claims_figure():
    # "Firesprite is the developer" cited a sentence that also held "30fps" (2026-12-20).
    first = claim(PCG, "Cloud Imperium makes it", "Cloud Imperium's game has a release date of June 30, 2027.")
    assert judge(first=first) is None


def test_a_date_worked_out_from_today_does_not_count():
    first = claim(PCG, "June 30, 2027", "Squadron 42 has a release date.")
    assert judge(first=first) is None


def test_the_headline_may_add_no_figure_of_its_own():
    headline = "Squadron 42 release date is June 2027 at $59.99"
    assert judge(central=claim(GOL, headline, "It has a release date.")) is None


@pytest.mark.parametrize("headline", [
    "Actor Lance Henriksen has died at 86",
    "Squadron 42 release date: director accused over June 2027 trailer",
    "Rumor: Squadron 42 release date is June 2027",
])
def test_news_about_people_and_rumors_never_confirm(headline):
    assert judge(central=claim(GOL, headline, "It has a release date."), title=headline) is None


def test_another_outlets_date_claim_on_the_same_topic_counts():
    # Polygon's own date claim sat outside the group the model built (2026-12-21).
    central = claim(GOL, "Squadron 42 officially gets a release date", "")
    central["evidence"]["quote_found"] = False
    studio = claim(PCG, "Squadron 42 arrives June 30, 2027", "Squadron 42 arrives 30th June 2027.")
    by_url = facts._sources_by_url([
        source(PCG, "Eurogamer", "ign", studio["quote"]), source(GOL, "Polygon", "valnet", "It is out June 30, 2027."),
    ])

    def run(other):
        return facts.matching_figures_confirmation(
            [central, studio], central, by_url, title=central["value"], entities=ENTITIES, others=[other])

    assert run(claim(GOL, "releases on June 30, 2027", "It is out June 30, 2027.",
                     label="Squadron 42 platforms and release date"))
    assert run(claim(GOL, "June 30, 2027", "It is out June 30, 2027.", label="Squadron 42 sale ends")) is None


@pytest.mark.parametrize("text, entity, named", [
    ("Squadron 42 release date", "Star Citizen Spinoff Squadron 42", True),
    ("Grand Theft Auto V sales", "Grand Theft Auto VI", False),
    ("Star Citizen funding", "Star Citizen Spinoff Squadron 42", False),
])
def test_the_end_of_a_long_stored_name_still_names_the_story(text, entity, named):
    assert facts._names_story({"claim": text, "value": "June 30, 2027"}, [entity]) is named


def test_the_rule_can_be_switched_off(monkeypatch):
    monkeypatch.setattr(facts, "load_config", lambda: {"facts": {"matching_figures": False}})
    assert facts._matching_figures_enabled() is False


# --- a headline claim that cites nothing, and the new cues ----------------------------

HEADLINE = "NetEase shuts down Destiny: Rising servers in January"


def cite(sentence, **fields):
    item = {"claim": "Destiny: Rising shutdown", "value": HEADLINE, "kind": "reported", "quote_ids": [],
            "attribution_ids": [], "speaker": "", "speaker_type": "none", **fields}
    return facts._cite_claim_evidence(
        item, [HEADLINE, "A paragraph about something else.", sentence], aliases={}, entities=["Destiny: Rising"])


def test_a_headline_claim_takes_the_body_sentence_that_states_it():
    sentence = "Destiny: Rising servers shut down in January, ending the shutdown saga."
    cited = cite(sentence)
    assert cited["quote"] == sentence
    assert cited["speaker"] == ""


def test_the_looked_up_sentence_credits_a_known_company_that_says_it():
    cited = cite("NetEase has announced that Destiny: Rising servers will shut down in January.")
    assert cited["speaker"] == "NetEase"
    assert cited["attribution_quote"].startswith("NetEase has announced")


def test_an_unknown_name_is_not_credited():
    assert cite("Fanboy99 has announced that Destiny: Rising servers will shut down in January.")["speaker"] == ""


def test_a_sentence_that_says_the_opposite_is_not_used():
    assert not cite("NetEase has not announced that Destiny: Rising servers shut down in January.").get("quote")


def test_a_claim_that_does_not_restate_the_headline_is_left_alone():
    assert not cite("Destiny: Rising servers shut down in January.", value="Players are upset about refunds").get("quote")


@pytest.mark.parametrize("sentence", [
    "Until Dawn 2 joins the list, with Sony confirming that it runs at 30fps.",
    "Sony released a teaser video confirming that Until Dawn 2 runs at 30fps.",
])
def test_confirming_credits_the_company(sentence):
    item = {"claim": "Until Dawn 2 frame rate", "value": "Until Dawn 2 runs at 30fps", "kind": "confirmed",
            "source_url": PCG, "quote_ids": [1], "attribution_ids": [], "speaker": "Sony",
            "speaker_type": "organization"}
    item = facts._cite_claim_evidence(item, ["Until Dawn 2", sentence], aliases={}, entities=["Until Dawn 2"])
    result = facts.verify_evidence(item, sentence, "Until Dawn 2", "KitGuru", entities=["Until Dawn 2"])
    assert result["ok"], result["reason"]


def test_without_the_company_confirming_is_not_a_credit():
    sentence = "Until Dawn 2 runs at 30fps, without Sony confirming it."
    item = {"claim": "Until Dawn 2 frame rate", "value": "Until Dawn 2 runs at 30fps", "kind": "confirmed",
            "quote": sentence, "attribution_quote": "without Sony confirming", "speaker": "Sony",
            "speaker_type": "organization"}
    assert not facts.verify_evidence(item, sentence, "Until Dawn 2", "KitGuru", entities=["Until Dawn 2"])["ok"]
