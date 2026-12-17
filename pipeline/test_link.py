import datetime as dt

import link

NOW = dt.datetime(2026, 10, 9, 12, 0, 0, tzinfo=dt.timezone.utc)


def article(id, title, category, pub_date, entities):
    return {
        "id": id,
        "title": title,
        "category": category,
        "pubDate": pub_date,
        "entities": entities,
    }


def base_articles():
    return [
        article("a0", "Roundup of the week", "hardware", "2026-10-09T12:00:00+00:00", ["NVIDIA", "GeForce RTX 5090", "PlayStation 5"]),
        article("a1", "NVIDIA RTX 5090 review: the fastest GPU", "hardware", "2026-10-01T12:00:00+00:00", ["NVIDIA", "GeForce RTX 5090"]),
        article("a2", "PlayStation 5 Pro price and release details", "playstation", "2026-10-05T12:00:00+00:00", ["PlayStation 5"]),
        article("a3", "Xbox Series X gets a new dashboard", "xbox", "2026-10-08T12:00:00+00:00", ["Xbox Series X"]),
    ]


SELF = """---
title: Roundup of the week
---

## What happened

The GeForce RTX 5090 and the PlayStation 5 dominate the news, while the Xbox Series X waits.
"""


# --- index -------------------------------------------------------------------


def test_build_index_records_entities_and_keywords(tmp_path):
    path = tmp_path / "index.json"
    index = link.build_index(base_articles(), path)
    assert path.is_file()
    assert link.load_index(path)["by_entity"]["nvidia"] == ["a0", "a1"]
    assert "geforce rtx 5090" in index["by_entity"]
    assert index["articles"][1]["url"] == "/news/a1"


# --- related -----------------------------------------------------------------


def test_select_related_ranks_shared_entity_and_category():
    index = link.build_index(base_articles())
    related = link.select_related(index, "a0", now=NOW)
    assert related[0]["id"] == "a1"
    assert all(item["id"] != "a0" for item in related)
    assert len(related) <= link.RELATED_LIMIT


def test_select_related_skips_articles_younger_than_a_day():
    articles = base_articles() + [
        article("a4", "NVIDIA teaser", "hardware", "2026-10-09T06:00:00+00:00", ["NVIDIA"])
    ]
    related = link.select_related(link.build_index(articles), "a0", now=NOW)
    assert all(item["id"] != "a4" for item in related)


# --- inline links ------------------------------------------------------------


def test_add_links_inserts_one_link_per_target():
    index = link.build_index(base_articles())
    result = link.add_links(SELF, index, self_id="a0", now=NOW)
    ids = [item["id"] for item in result.links]
    # Only the specific product links; the platforms (PlayStation 5, Xbox Series X) never do.
    assert ids == ["a1"]
    assert result.article.count("/news/a1") == 1
    assert "[PlayStation 5]" not in result.article and "[Xbox Series X]" not in result.article


def test_add_links_never_touches_headings():
    body = "---\ntitle: t\n---\n\n## GeForce RTX 5090 goes on sale\n\nThe card is here.\n"
    index = link.build_index(base_articles())
    result = link.add_links(body, index, self_id="a0", now=NOW)
    assert result.links == []
    assert "## GeForce RTX 5090 goes on sale" in result.article


def test_add_links_caps_at_max_links():
    articles = [
        article("s", "Self", "pc", "2026-10-09T00:00:00+00:00", []),
    ]
    names = ["Alpha One", "Beta Two", "Gamma Three", "Delta Four", "Epsilon Five", "Zeta Six"]
    for i, name in enumerate(names):
        articles.append(article(f"t{i}", f"{name} story", "pc", "2026-10-01T00:00:00+00:00", [name]))
    self_body = "---\ntitle: s\n---\n\n## Body\n\n" + " and ".join(names) + " all happened.\n"
    result = link.add_links(self_body, link.build_index(articles), self_id="s", now=NOW)
    assert len(result.links) == link.MAX_LINKS


def test_add_links_never_inside_existing_links_or_urls():
    body = "---\ntitle: t\n---\n\n## Body\n\nSee [GeForce RTX 5090 review](/news/a1) and https://example.com/GeForce-RTX-5090 here.\n"
    index = link.build_index(base_articles())
    result = link.add_links(body, index, self_id="a0", now=NOW)
    assert all(item["id"] != "a1" for item in result.links)


def test_add_links_skips_code_fences():
    body = "---\ntitle: t\n---\n\n## Body\n\n```\nGeForce RTX 5090\n```\n"
    index = link.build_index(base_articles())
    result = link.add_links(body, index, self_id="a0", now=NOW)
    assert result.links == []


def test_add_links_skips_sources_section_and_adds_none():
    body = "---\ntitle: t\n---\n\n## Body\n\nNothing here.\n\n## Sources\n\n- GeForce RTX 5090 launch\n"
    index = link.build_index(base_articles())
    result = link.add_links(body, index, self_id="a0", now=NOW)
    assert result.links == []
    assert result.article.count("## Sources") == 1
    assert link.has_sources_section(result.article)


def test_add_links_no_matches_adds_nothing():
    body = "---\ntitle: t\n---\n\n## Body\n\nNothing relevant in this sentence.\n"
    index = link.build_index(base_articles())
    result = link.add_links(body, index, self_id="a0", now=NOW)
    assert result.links == []


def test_add_links_never_self_links():
    index = link.build_index(base_articles())
    result = link.add_links(SELF, index, self_id="a0", now=NOW)
    assert all(item["id"] != "a0" for item in result.links)


def test_add_links_preserves_front_matter():
    index = link.build_index(base_articles())
    result = link.add_links(SELF, index, self_id="a0", now=NOW)
    assert result.article.startswith("---\ntitle: Roundup of the week\n---\n")


# --- title keywords are proper nouns, not everyday headline words ---------------------------------


def test_keywords_are_the_capitalized_words_after_the_first():
    assert link._keywords("Dragon's Dogma 2 adds Delicious in Dungeon collaboration") == ["dogma", "delicious", "dungeon"]
    assert link._keywords("Nintendo has no plans for another Nintendo Switch 2 price hike") == ["nintendo", "switch"]


def test_everyday_headline_words_are_never_keywords():
    words = link._keywords("Sony delays the update and adds a price hike after launches")
    assert words == []


def test_months_weekdays_numbers_and_the_first_word_are_never_keywords():
    assert link._keywords("Path of Exile 2 launches on December 11, 2026") == ["exile"]
    assert link._keywords("Valhalla update lands on Friday with Anticipated changes") == ["anticipated"]
    assert link._keywords("") == [] and link._keywords(None) == []


def test_repeated_proper_nouns_are_kept_once():
    assert link._keywords("Nintendo news: Switch Online adds Switch classics") == ["switch", "online"]


def test_a_common_word_in_a_new_article_does_not_link_to_an_unrelated_one():
    # The bug: "adds" came from another article's headline and was linked in this body.
    older = article("dd2", "Dragon's Dogma 2 adds Delicious in Dungeon collaboration", "gaming-news", "2026-10-01T12:00:00+00:00", ["Dragon's Dogma 2"])
    index = link.build_index([older])
    body = "---\ntitle: t\n---\n\n## What happened\n\nThe endgame adds over 25 new maps, and the update brings a collaboration with nobody.\n"
    result = link.add_links(body, index, self_id="poe", now=NOW)
    assert result.links == [] and "](/news/dd2)" not in result.article


def test_a_real_name_from_the_headline_still_links():
    older = article("dd2", "Dragon's Dogma 2 adds Delicious in Dungeon collaboration", "gaming-news", "2026-10-01T12:00:00+00:00", ["Dragon's Dogma 2", "Delicious in Dungeon"])
    index = link.build_index([older])
    body = "---\ntitle: t\n---\n\n## What happened\n\nFans of Delicious in Dungeon have another game to try this month.\n"
    result = link.add_links(body, index, self_id="poe", now=NOW)
    assert [item["id"] for item in result.links] == ["dd2"]


# --- an article is a link target only for what its headline is about -----------------------------


def test_about_needs_at_least_half_of_the_entitys_words_in_the_title():
    assert link._about("Nintendo Switch 2", "Nintendo has no plans for another Nintendo Switch 2 price hike")
    assert link._about("GeForce RTX 5090", "NVIDIA RTX 5090 review: the fastest GPU")
    assert link._about("Valve", "Valve ships a new Steam update")
    assert not link._about("PlayStation 5", "Dragon's Dogma 2 adds Delicious in Dungeon collaboration")
    assert not link._about("Xbox Series X", "Xbox Game Pass price rises again")
    assert not link._about("", "Anything") and not link._about("Valve", "")


def test_a_platform_an_article_merely_lists_does_not_link_to_it():
    older = article(
        "dd2", "Dragon's Dogma 2 adds Delicious in Dungeon collaboration", "gaming-news",
        "2026-10-01T12:00:00+00:00", ["PlayStation 5", "Xbox Series X", "Capcom"],
    )
    index = link.build_index([older])
    body = "---\ntitle: t\n---\n\n## What happened\n\nThe game ships on PlayStation 5 and Xbox Series X, and Capcom has said nothing.\n"
    assert link.add_links(body, index, self_id="poe", now=NOW).links == []


def test_the_article_a_headline_is_about_still_links_on_that_entity():
    older = article(
        "hcE", "Halo: Campaign Evolved update adds Firefight mode in 2026", "xbox",
        "2026-10-01T12:00:00+00:00", ["Halo: Campaign Evolved", "Xbox Series X"],
    )
    index = link.build_index([older])
    body = "---\ntitle: t\n---\n\n## What happened\n\nHalo: Campaign Evolved is out now, and Xbox Series X owners get it first.\n"
    result = link.add_links(body, index, self_id="poe", now=NOW)
    assert [item["id"] for item in result.links] == ["hcE"] and result.links[0]["term"] == "Halo: Campaign Evolved"
    assert "[Xbox Series X]" not in result.article


# --- platforms, stores and everyday words are never a link (2026-12-17) ----------------------------


def test_a_platform_never_links_even_when_the_headline_is_about_it():
    # Live bug: "Switch" and "Nintendo Switch 2" in every new story linked to one price-hike article.
    older = article(
        "sw2", "Nintendo has no plans for another Nintendo Switch 2 price hike", "nintendo",
        "2026-10-01T12:00:00+00:00", ["Nintendo", "Nintendo Switch 2"],
    )
    body = "---\ntitle: t\n---\n\n## What happened\n\nIt comes to Nintendo Switch 2 and Nintendo later.\n"
    assert link.add_links(body, link.build_index([older]), self_id="poe", now=NOW).links == []


def test_pc_never_links_to_a_story_whose_headline_says_pc():
    # Live bug: 17 articles linked "PC" to the NieR: Automata file-size story.
    older = article(
        "nier", "NieR: Automata update inflates PC file size to 366GB", "pc",
        "2026-10-01T12:00:00+00:00", ["Nier: Automata", "PC", "Steam"],
    )
    body = "---\ntitle: t\n---\n\n## What happened\n\nThe game is planned for PC and Steam.\n"
    assert link.add_links(body, link.build_index([older]), self_id="poe", now=NOW).links == []


def test_a_junk_entity_like_game_never_links():
    # Live bug: a story listed "Game" as an entity and its headline ends in "game", so every "game" linked to it.
    older = article(
        "tp", "Twin Peaks gets an official isometric adventure game", "gaming-news",
        "2026-10-01T12:00:00+00:00", ["Twin Peaks", "Game"],
    )
    body = "---\ntitle: t\n---\n\n## What happened\n\nThe Game is planned for spring.\n"
    assert link.add_links(body, link.build_index([older]), self_id="poe", now=NOW).links == []


def test_an_entity_many_articles_share_never_links():
    stories = [
        article(f"c{i}", f"Capcom reveals story number {i}", "gaming-news", "2026-10-01T12:00:00+00:00", ["Capcom"])
        for i in range(link.HUB_MIN_ARTICLES)
    ]
    body = "---\ntitle: t\n---\n\n## What happened\n\nCapcom made it.\n"
    assert link.add_links(body, link.build_index(stories), self_id="poe", now=NOW).links == []


def test_a_title_keyword_that_is_no_entity_of_the_target_never_links():
    older = article("nioh", "Nioh 3 and Complete Edition arrive on Xbox", "xbox", "2026-10-01T12:00:00+00:00", ["Nioh 3"])
    body = "---\ntitle: t\n---\n\n## What happened\n\nThe bundle includes the Edition, according to Koei Tecmo.\n"
    assert link.add_links(body, link.build_index([older]), self_id="poe", now=NOW).links == []


def test_bad_links_already_in_a_draft_become_plain_text_and_good_ones_stay():
    older = article("tp", "Twin Peaks gets an official isometric adventure game", "gaming-news", "2026-10-01T12:00:00+00:00", ["Twin Peaks"])
    index = link.build_index([older])
    body = (
        "---\ntitle: t\n---\n\n## What happened\n\nThe [game](/news/tp) is out on [PC](/news/tp), "
        "and [Twin Peaks](/news/tp) fans can play.\n"
    )
    result = link.add_links(body, index, self_id="poe", now=NOW)
    assert "The game is out on PC," in result.article
    assert "[Twin Peaks](/news/tp)" in result.article


def test_bad_internal_link_rule():
    assert link.bad_internal_link("PC", "NieR: Automata update inflates PC file size to 366GB")
    assert link.bad_internal_link("game", "Twin Peaks gets an official isometric adventure game")
    assert link.bad_internal_link("Sony", "Hounded is a dog game") is not None
    assert link.bad_internal_link("Twin Peaks", "Mega Man: Dual Override launches") is not None
    assert link.bad_internal_link("Twin Peaks", "Twin Peaks gets an official isometric adventure game") is None


def test_related_articles_still_use_every_listed_entity():
    # Linking is narrow, but "related articles" may rank on any shared entity.
    older = article("dd2", "Dragon's Dogma 2 adds a collaboration", "gaming-news", "2026-10-01T12:00:00+00:00", ["PlayStation 5"])
    newer = article("poe", "Path of Exile 2 launches in December", "gaming-news", "2026-11-05T12:00:00+00:00", ["PlayStation 5"])
    index = link.build_index([older, newer])
    assert [r["id"] for r in link.select_related(index, "poe", now=NOW + dt.timedelta(days=40))] == ["dd2"]


def test_everyday_capitalized_stopwords_and_short_words_are_not_keywords():
    assert link._keywords("Update on News With Many PS5 Pro Changes") == ["changes"]


# --- a link never splits a longer name, and a title keyword only links a proper noun ---------------------------

def real_case_articles():
    return [
        article("me", "Lenny Kravitz brings Bawma to Hitman", "gaming-news", "2026-10-09T12:00:00+00:00", []),
        article("gta", "Grand Theft Auto VI launches on PlayStation 5 and Xbox Cloud", "gaming-news",
                "2026-10-01T12:00:00+00:00", ["Grand Theft Auto VI"]),
        article("nioh", "Nioh 3 and Complete Edition arrive on Xbox on January 28, 2027", "xbox",
                "2026-10-01T12:00:00+00:00", ["Nioh 3", "Nioh 3 Complete Edition"]),
        article("halo", "Halo Infinite adds Firefight mode", "xbox",
                "2026-10-01T12:00:00+00:00", ["Halo Infinite", "Firefight"]),
    ]


def body_of(text):
    return "---\ntitle: Lenny Kravitz brings Bawma to Hitman\n---\n\n## What happened\n\n" + text + "\n"


def linked(text):
    return link.add_links(body_of(text), link.build_index(real_case_articles()), self_id="me", now=NOW)


def test_a_word_inside_a_longer_name_is_never_linked():
    # From the 2026-11-27 run: "Xbox One" became "[Xbox](/news/...) One" and the gate failed the draft.
    result = linked("Players can take on the target on Xbox One, PC and Xbox Series X|S.")
    assert result.links == []
    assert "Xbox One" in result.article


def test_the_same_word_on_its_own_is_still_linked():
    result = linked("The mission is also playable in Firefight with friends.")
    assert [item["term"] for item in result.links] == ["Firefight"]


def test_a_word_after_a_capitalized_word_mid_sentence_is_part_of_that_name():
    result = linked("Fans of the Microsoft Xbox can play it.")
    assert result.links == []


def test_a_capitalized_first_word_does_not_make_the_next_word_part_of_a_name():
    result = linked("The Firefight version arrives later.")
    assert [item["term"] for item in result.links] == ["Firefight"]


def test_a_title_keyword_never_links_an_everyday_lowercase_word():
    # From the same run: the verb "complete" linked to "Nioh 3 and Complete Edition ...".
    result = linked("Players who complete The Mutiny unlock a suit.")
    assert result.links == []


def test_a_title_keyword_at_the_start_of_a_sentence_is_not_linked():
    result = linked("It is fun. Complete the mission to unlock a suit.")
    assert result.links == []


def test_a_title_keyword_written_as_a_proper_noun_is_still_linked():
    result = linked("The bundle is part of the Complete, according to Koei Tecmo.")
    assert [item["id"] for item in result.links] == ["nioh"]
