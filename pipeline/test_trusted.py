"""Outlets trusted for their own first-hand work (config.yaml sources[].trusted_for).

Owner-requested 2026-12-02: GamersNexus, Tom's Hardware, Eurogamer and the others are good in
their own areas, so their own testing, match results and interviews confirm a story alone --
without making them tier 1, which would let one outlet's relayed report or leak publish as fact.
"""

import cluster
import facts
import gates
import write


def source(name, url, owner, text="", tier=2):
    return {"source_name": name, "link": url, "owner": owner, "tier": tier, "text": text, "region": "global"}


def claim(url, *, speaker="", speaker_type="none", kind="confirmed", quote="", attribution="", ok=True,
          self_reference=False):
    return {
        "claim": quote, "value": "", "source_url": url, "speaker": speaker, "origin": speaker or "unstated",
        "speaker_type": speaker_type, "kind": kind, "quote": quote, "attribution_quote": attribution,
        "evidence": {"quote_found": True, "ok": ok, "self_reference": self_reference},
    }


INTERVIEW_TEXT = (
    "Hideo Kojima told Eurogamer that OD will be released in 2027. "
    "The game is being made with Xbox Game Studios."
)
URL = "https://eurogamer.net/od"


def confirm(claims, sources):
    by_url = {facts._source_url_key(item["link"]): item for item in sources}
    return facts.evidence_confirmation(claims, by_url, aliases={})


def test_the_trusted_areas_come_from_the_source_list():
    assert facts.trusted_areas("GamersNexus") == {"own_tests", "interviews"}
    assert facts.trusted_areas("VLR.gg") == {"match_results"}
    assert facts.trusted_areas("Eurogamer") == {"interviews"}
    assert facts.trusted_areas("Insider Gaming") == set()  # leaks never confirm alone
    assert facts.trusted_areas("Dexerto") == set()


def test_a_persons_interview_with_a_trusted_outlet_confirms_alone():
    quote = "hideo kojima told eurogamer that od will be released in 2027."
    result = confirm(
        [claim(URL, speaker="Hideo Kojima", speaker_type="person", kind="statement", quote=quote,
               attribution="hideo kojima told eurogamer")],
        [source("Eurogamer", URL, "gamer-network", INTERVIEW_TEXT)],
    )
    assert result["confirmed"] is True and result["rule"] == "trusted-outlet"
    assert result["trusted_outlet"] == {"outlet": "Eurogamer", "area": "interviews", "speaker": "Hideo Kojima"}


def test_a_quote_the_outlet_relays_from_elsewhere_is_not_its_interview():
    text = "Hideo Kojima said on X that OD will be released in 2027."
    result = confirm(
        [claim(URL, speaker="Hideo Kojima", speaker_type="person", kind="statement",
               quote="hideo kojima said on x that od will be released in 2027.", attribution="hideo kojima said")],
        [source("Eurogamer", URL, "gamer-network", text)],
    )
    assert result["confirmed"] is False


def test_an_untrusted_outlets_interview_does_not_confirm_alone():
    url = "https://dexerto.com/od"
    result = confirm(
        [claim(url, speaker="Hideo Kojima", speaker_type="person", kind="statement",
               quote="hideo kojima told dexerto that od will be released in 2027.",
               attribution="hideo kojima told dexerto")],
        [source("Dexerto", url, "dexerto", "Hideo Kojima told Dexerto that OD will be released in 2027.")],
    )
    assert result["confirmed"] is False


def test_a_rumor_never_confirms_even_from_a_trusted_outlet():
    result = confirm(
        [claim(URL, speaker="Hideo Kojima", speaker_type="person", kind="rumor",
               quote="hideo kojima told eurogamer that od will be released in 2027.",
               attribution="hideo kojima told eurogamer")],
        [source("Eurogamer", URL, "gamer-network", INTERVIEW_TEXT)],
    )
    assert result["confirmed"] is False


def test_a_hardware_outlets_own_benchmarks_confirm_alone():
    url = "https://gamersnexus.net/rtx"
    quote = "in our testing, the rtx 5090 ran 31% faster than the rtx 4090 at 4k."
    result = confirm(
        [claim(url, speaker="GamersNexus", speaker_type="outlet", quote=quote, ok=False, self_reference=True)],
        [source("GamersNexus", url, "gamersnexus")],
    )
    assert result["rule"] == "trusted-outlet" and result["trusted_outlet"]["area"] == "own_tests"


def test_a_hardware_outlets_own_voice_without_testing_does_not_confirm():
    url = "https://gamersnexus.net/rtx"
    result = confirm(
        [claim(url, speaker="GamersNexus", speaker_type="outlet", quote="nvidia will launch the rtx 5090 in may.",
               ok=False, self_reference=True)],
        [source("GamersNexus", url, "gamersnexus")],
    )
    assert result["confirmed"] is False


def test_testing_is_trusted_only_for_the_testing_outlets():
    url = "https://pcgamer.com/rtx"
    result = confirm(
        [claim(url, speaker="PC Gamer", speaker_type="outlet", quote="in our testing, the rtx 5090 ran 31% faster.",
               ok=False, self_reference=True)],
        [source("PC Gamer", url, "future")],
    )
    assert result["confirmed"] is False


def test_esports_match_results_confirm_alone():
    url = "https://vlr.gg/123"
    result = confirm(
        [claim(url, quote="fnatic defeated sentinels 2-1 to win the grand final.")],
        [source("VLR.gg", url, "vlr")],
    )
    assert result["rule"] == "trusted-outlet" and result["trusted_outlet"]["area"] == "match_results"


def test_a_tier_3_page_never_confirms():
    url = "https://vlr.gg/123"
    result = confirm(
        [claim(url, quote="fnatic defeated sentinels 2-1 to win the grand final.")],
        [source("VLR.gg", url, "vlr", tier=3)],
    )
    assert result["confirmed"] is False


def test_the_writer_credits_the_interview_and_may_name_the_outlet():
    sheet = {
        "confirmation": {"rule": "trusted-outlet", "confirmed": True,
                         "trusted_outlet": {"outlet": "Eurogamer", "area": "interviews", "speaker": "Hideo Kojima"}},
        "sources": [{"source_name": "Eurogamer", "link": URL}],
        "claims": [{"claim": "OD releases in 2027", "origin": "Hideo Kojima", "kind": "statement"}],
    }
    assert "Hideo Kojima told Eurogamer" in write.trusted_outlet_note(sheet)
    assert gates.outlets_named("Hideo Kojima told Eurogamer that OD arrives in 2027.", sheet) == []
    other = {**sheet, "confirmation": {"rule": "two-independent-origins", "confirmed": True}}
    assert write.trusted_outlet_note(other) == ""
    assert gates.outlets_named("Hideo Kojima told Eurogamer that OD arrives in 2027.", other) == ["Eurogamer"]


def test_stories_from_trusted_outlets_are_picked_first_within_a_tier():
    items = [
        {"title": "Fnatic wins VCT Masters Toronto grand final", "link": "https://vlr.gg/1", "source_name": "VLR.gg",
         "tier": 2, "owner": "vlr", "published": "2026-12-02T08:00:00+00:00"},
        {"title": "Nintendo Switch 2 sales pass 20 million units worldwide", "link": "https://dexerto.com/2",
         "source_name": "Dexerto", "tier": 2, "owner": "dexerto", "published": "2026-12-02T10:00:00+00:00"},
    ]
    import datetime as dt
    stories = cluster.cluster_items(items, now=dt.datetime(2026, 12, 2, 11, tzinfo=dt.timezone.utc))
    assert [story["trusted"] for story in stories] == [True, False]
