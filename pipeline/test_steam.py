"""Tests for the automatic Steam key art stage. Nothing here touches the network."""

import io
import json
import urllib.parse

import pytest
from PIL import Image

import images
import steam

TITLE = "Path of Exile 2 launches on December 11, 2026"
ENTITIES = ["Path of Exile 2", "Grinding Gear Games"]
APP = 2694490
SHOT = f"https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/{APP}/ss_abc.1920x1080.jpg?t=1"
HERO = steam.LIBRARY_HERO_URL.format(app_id=APP)


def jpg(width=1920, height=620):
    buffer = io.BytesIO()
    image = Image.new("RGB", (width, height), (20, 60, 140))
    image.paste((240, 240, 240), (0, 0, width // 2, height // 2))  # a white block: a single flat colour would be refused as a blank picture
    image.save(buffer, "JPEG")
    return buffer.getvalue()


def search_url(term):
    return steam.SEARCH_URL.format(term=urllib.parse.quote(term))


def search_json(*items):
    return (200, "application/json", json.dumps({"total": len(items), "items": [
        {"type": "app", "id": i, "name": n} for i, n in items]}).encode())


def details_json(app_id=APP, **data):
    base = {"type": "game", "name": "Path of Exile 2", "developers": ["Grinding Gear Games"],
            "publishers": ["Grinding Gear Games"], "screenshots": [{"id": 0, "path_full": SHOT}],
            "content_descriptors": {"ids": [2, 5]}}
    base.update(data)
    return (200, "application/json", json.dumps({str(app_id): {"success": True, "data": base}}).encode())


class Fake:
    """A stand-in for fetch(): a table of URL -> (status, type, body), unknown URLs are 404."""

    def __init__(self, routes):
        self.routes, self.calls = dict(routes), []

    def __call__(self, url):
        self.calls.append(url)
        answer = self.routes.get(url, (404, "", b""))
        if isinstance(answer, Exception):
            raise answer
        return answer


def happy():
    return Fake({
        search_url("Path of Exile 2"): search_json((APP, "Path of Exile 2"), (238960, "Path of Exile")),
        steam.DETAILS_URL.format(app_id=APP): details_json(),
        HERO: (200, "image/jpeg", jpg()),
        SHOT: (200, "image/jpeg", jpg(1920, 1080)),
    })


def find(fake, tmp_path, **kwargs):
    kwargs.setdefault("title", TITLE)
    kwargs.setdefault("entities", ENTITIES)
    return steam.find_hero(slug="poe-2", public_dir=tmp_path, fetch=fake, **kwargs)


# --- which URLs may be fetched ----------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://store.steampowered.com/api/appdetails?appids=1",
    "https://cdn.cloudflare.steamstatic.com/steam/apps/1/library_hero.jpg",
    "https://shared.akamai.steamstatic.com/store_item_assets/steam/apps/1/ss.jpg?t=1",
])
def test_steam_links_are_allowed(url):
    assert steam.allowed_url(url)


@pytest.mark.parametrize("url", [
    "http://store.steampowered.com/api/appdetails", "https://evil.example/x.jpg",
    "https://store.steampowered.com.evil.example/x", "https://evilsteamstatic.com/x.jpg",
    "https://user@store.steampowered.com/x", "ftp://store.steampowered.com/x", "", None, "not a url",
])
def test_anything_else_is_refused(url):
    assert not steam.allowed_url(url)


def test_the_real_fetch_refuses_a_link_off_steam_without_touching_the_network():
    with pytest.raises(steam.SteamError, match="not an https Steam link"):
        steam.default_fetch("https://evil.example/x.jpg")


# --- matching ------------------------------------------------------------------------------------


def test_names_are_compared_without_case_apostrophes_trademarks_or_accents():
    assert steam.normalize("Dragon’s Dogma™ 2") == steam.normalize("Dragons Dogma 2") == ["dragons", "dogma", "2"]
    assert steam.normalize("Pokémon") == ["pokemon"] and steam.normalize(None) == []
    assert steam.normalize("Hades™ & Dogma® 2℠") == ["hades", "dogma", "2"]


def test_the_game_whose_name_is_in_the_headline_wins_and_the_longest_name_beats_a_prefix():
    items = [{"id": 1, "name": "Path of Exile"}, {"id": 2, "name": "Path of Exile 2"}, {"id": 3, "name": "Exile Tales"}]
    assert steam.match_game(items, TITLE, ENTITIES)["id"] == 2
    # With the sequel missing from the results, its prefix is an earlier game, not the one in the news.
    assert steam.match_game(items[:1], TITLE, ENTITIES) is None


def test_a_game_whose_name_is_not_in_the_headline_is_not_matched():
    items = [{"id": 1, "name": "Dragon's Crown"}, {"id": 2, "name": "Dogma"}]
    assert steam.match_game(items, "Dragon's Dogma 2 adds a collaboration") is None
    assert steam.match_game([], TITLE) is None and steam.match_game([{"id": 1}], TITLE) is None


def test_a_one_word_name_must_be_a_proper_name_the_headline_stands_on():
    control = [{"id": 1, "name": "Control"}]
    assert steam.match_game(control, "Remedy wants more control over Alan Wake 2 sales", ["Remedy"]) is None
    assert steam.match_game(control, "Control gets a release window", ["Control"])["id"] == 1
    assert steam.match_game(control, "Control 2 gets a release window", ["Control"]) is None


def test_the_apostrophe_a_headline_loses_does_not_stop_a_match():
    assert steam.match_game([{"id": 1, "name": "Dragon's Dogma 2"}], "Dragon's Dogma 2 adds Delicious in Dungeon collaboration")["id"] == 1


def test_search_terms_are_the_headlines_names_longest_first_without_repeats_up_to_the_limit():
    terms = steam.search_terms("Nintendo has no plans for another Nintendo Switch 2 price hike", ["Nintendo Switch 2", "Capcom"], 5)
    assert terms[0] == "Nintendo Switch 2" and "Capcom" not in terms and len(terms) == len(set(t.lower() for t in terms))
    assert len(steam.search_terms(TITLE, ENTITIES, 1)) == 1 and steam.search_terms("", [], 3) == []


# --- talking to Steam ------------------------------------------------------------------------------


def test_search_returns_only_well_formed_apps():
    body = json.dumps({"items": [{"id": 1, "name": "A"}, {"id": "x", "name": "B"}, {"id": 3}, "junk", {"id": 4, "name": "D"}]}).encode()
    assert steam.search_games("x", Fake({search_url("x"): (200, "application/json", body)})) == [{"id": 1, "name": "A"}, {"id": 4, "name": "D"}]


@pytest.mark.parametrize("answer", [(500, "", b""), (200, "text/html", b"<html>"), (200, "application/json", b"[1,2]")])
def test_a_bad_answer_is_an_error_or_no_results(answer):
    fake = Fake({search_url("x"): answer})
    try:
        assert steam.search_games("x", fake) == []
    except steam.SteamError:
        pass


def test_only_a_game_that_may_be_shown_has_details():
    ok = Fake({steam.DETAILS_URL.format(app_id=1): details_json(1)})
    assert steam.game_details(1, ok)["name"] == "Path of Exile 2"
    for kind in ("dlc", "demo", "advertising", "music", "mod"):
        assert steam.game_details(1, Fake({steam.DETAILS_URL.format(app_id=1): details_json(1, type=kind)})) is None


@pytest.mark.parametrize("ids,shown", [([1, 2, 5], True), ([3], False), ([4], False), ([2, 3], False), ([], True)])
def test_adult_content_descriptors_hide_the_picture(ids, shown):
    fake = Fake({steam.DETAILS_URL.format(app_id=1): details_json(1, content_descriptors={"ids": ids})})
    assert (steam.game_details(1, fake) is not None) is shown


def test_an_app_steam_reports_as_failed_has_no_details():
    body = json.dumps({"1": {"success": False}}).encode()
    assert steam.game_details(1, Fake({steam.DETAILS_URL.format(app_id=1): (200, "application/json", body)})) is None


def test_picture_candidates_are_the_library_art_then_screenshots_then_the_backdrop_on_steam_hosts_only():
    details = {"screenshots": [{"path_full": SHOT}, {"path_full": "https://evil.example/s.jpg"}, {"path_full": SHOT + "2"}, {}],
               "background_raw": "https://shared.akamai.steamstatic.com/bg.jpg"}
    urls = steam.image_candidates(7, details)
    assert urls[0] == steam.LIBRARY_HERO_URL.format(app_id=7) and urls[-1].endswith("bg.jpg")
    assert SHOT in urls and "https://evil.example/s.jpg" not in urls
    assert steam.image_candidates(7, {}) == [steam.LIBRARY_HERO_URL.format(app_id=7)]


# --- the whole lookup --------------------------------------------------------------------------------


def test_a_story_about_a_game_gets_its_steam_art_credited_and_passing_the_hero_check(tmp_path):
    result = find(happy(), tmp_path)
    hero = result["hero"]
    assert hero["src"] == "/images/poe-2.webp" and hero["license"] == "Steam store"
    assert hero["credit"] == "Grinding Gear Games" and hero["sourceUrl"] == f"https://store.steampowered.com/app/{APP}/"
    assert hero["alt"] == "A screenshot of Path of Exile 2 from its Steam store page"
    assert (hero["width"], hero["height"]) == (1600, 900)
    assert result["path"] == tmp_path / "images" / "poe-2.webp" and result["path"].is_file()
    assert images.hero_failures(hero, tmp_path) == []


def test_a_16_9_screenshot_is_preferred_over_the_thin_library_art(tmp_path):
    # Steam's library art is about 3:1 (1600x517 here): too thin for Discover's 1200x675 crop.
    fake = happy()
    result = find(fake, tmp_path)
    assert HERO in fake.calls and SHOT in fake.calls
    assert images.discover_ready(result["hero"]["width"], result["hero"]["height"])


def test_the_thin_library_art_is_still_used_when_nothing_better_exists(tmp_path):
    fake = happy()
    fake.routes[SHOT] = (404, "text/html", b"")
    result = find(fake, tmp_path)
    assert (result["hero"]["width"], result["hero"]["height"]) == (1600, 517)
    assert result["hero"]["alt"] == "Key art for Path of Exile 2 from its Steam store page"
    assert images.hero_failures(result["hero"], tmp_path) == []


def test_discover_ready_needs_a_1200_by_675_crop_at_16_9():
    assert images.discover_ready(1600, 900) and images.discover_ready(1200, 675)
    assert not images.discover_ready(1600, 517)   # Steam library art
    assert not images.discover_ready(1088, 612)   # too narrow
    assert images.discover_ready(1200, 1200)      # a square still gives 1200x675


def test_a_screenshot_is_used_when_there_is_no_library_art(tmp_path):
    fake = happy()
    fake.routes[HERO] = (404, "", b"")
    result = find(fake, tmp_path)
    assert SHOT in fake.calls and (result["hero"]["width"], result["hero"]["height"]) == (1600, 900)


def test_a_picture_too_narrow_or_not_an_image_is_skipped_for_the_next(tmp_path):
    fake = happy()
    fake.routes[HERO] = (200, "image/jpeg", jpg(600, 200))
    assert find(fake, tmp_path)["hero"]["height"] == 900
    fake.routes[HERO] = (200, "text/html", jpg())   # a readable picture, but the server did not call it one
    assert find(fake, tmp_path)["hero"]["height"] == 900


def test_no_usable_picture_means_no_hero_and_no_file(tmp_path):
    fake = happy()
    fake.routes[HERO] = (404, "", b"")
    fake.routes[SHOT] = (200, "image/jpeg", b"not an image")
    assert find(fake, tmp_path) is None and not (tmp_path / "images").exists()


def test_a_story_with_no_game_in_the_headline_asks_steam_nothing_about_details(tmp_path):
    fake = Fake({search_url("Nintendo Switch 2"): search_json((1, "Nintendo Switch Sports"))})
    assert find(fake, tmp_path, title="Nintendo has no plans for another Nintendo Switch 2 price hike", entities=["Nintendo Switch 2"]) is None
    assert not any("appdetails" in url for url in fake.calls)


def test_dlc_and_adult_apps_give_no_hero(tmp_path):
    for override in ({"type": "dlc"}, {"content_descriptors": {"ids": [3]}}):
        fake = happy()
        fake.routes[steam.DETAILS_URL.format(app_id=APP)] = details_json(**override)
        assert find(fake, tmp_path) is None and HERO not in fake.calls


def test_the_second_name_is_searched_when_the_first_finds_nothing(tmp_path):
    fake = Fake({
        search_url("Quasar Arena: Sentinel"): search_json(),
        search_url("Quasar Arena"): search_json((APP, "Quasar Arena: Sentinel")),
        steam.DETAILS_URL.format(app_id=APP): details_json(name="Quasar Arena: Sentinel"),
        HERO: (200, "image/jpeg", jpg()),
    })
    result = find(fake, tmp_path, title="Quasar Arena: Sentinel is official, with a release date still unknown", entities=["Quasar Arena"])
    assert result is not None and result["name"] == "Quasar Arena: Sentinel"
    assert [u for u in fake.calls if "storesearch" in u] == [search_url("Quasar Arena: Sentinel"), search_url("Quasar Arena")]


def test_only_the_allowed_number_of_searches_is_made(tmp_path):
    fake = Fake({})
    find(fake, tmp_path, title="Alpha Game and Beta Game and Gamma Game and Delta Game", entities=[],
         settings={**steam.DEFAULTS, "max_queries": 2})
    assert len([u for u in fake.calls if "storesearch" in u]) <= 2


def test_the_credit_falls_back_to_the_publisher_and_then_to_valve(tmp_path):
    fake = happy()
    fake.routes[steam.DETAILS_URL.format(app_id=APP)] = details_json(developers=[], publishers=["Some Publisher", "B", "C"])
    assert find(fake, tmp_path)["hero"]["credit"] == "Some Publisher, B"
    fake.routes[steam.DETAILS_URL.format(app_id=APP)] = details_json(developers=[], publishers=[])
    assert find(fake, tmp_path)["hero"]["credit"] == "Valve"


def test_switched_off_it_never_touches_steam(tmp_path):
    fake = happy()
    assert find(fake, tmp_path, settings={**steam.DEFAULTS, "enabled": False}) is None and fake.calls == []


def test_a_network_error_or_a_crash_never_escapes(tmp_path):
    down = Fake({search_url("Path of Exile 2"): steam.SteamError("could not reach Steam")})
    assert find(down, tmp_path) is None

    def boom(url):
        raise RuntimeError("unexpected")

    assert steam.find_hero(title=TITLE, entities=ENTITIES, slug="x", public_dir=tmp_path, fetch=boom) is None


def test_one_failed_picture_download_does_not_stop_the_next_candidate(tmp_path):
    fake = happy()
    fake.routes[HERO] = steam.SteamError("timed out")
    assert find(fake, tmp_path)["hero"]["height"] == 900


# --- config -----------------------------------------------------------------------------------------


def test_the_shipped_config_enables_steam_images_and_a_file_can_override_it(tmp_path):
    assert steam.load_steam_config()["enabled"] is True and steam.load_steam_config()["max_queries"] == 3
    path = tmp_path / "c.yaml"
    path.write_text("images:\n  steam:\n    enabled: false\n    max_queries: 5\n    timeout_seconds: true\n", encoding="utf-8")
    config = steam.load_steam_config(path)
    assert config["enabled"] is False and config["max_queries"] == 5 and config["timeout_seconds"] == 10
    path.write_text("images: [", encoding="utf-8")
    assert steam.load_steam_config(path) == steam.DEFAULTS and steam.load_steam_config(tmp_path / "none.yaml") == steam.DEFAULTS


# --- the step-by-step trace and the check command -------------------------------------------------------


def traced(fake, tmp_path, **kwargs):
    lines = []
    result = steam.find_hero(title=kwargs.pop("title", TITLE), entities=kwargs.pop("entities", ENTITIES), slug="poe-2",
                             public_dir=tmp_path, fetch=fake, trace=lines.append, **kwargs)
    return result, lines


def test_the_trace_reports_every_step_of_a_successful_lookup(tmp_path):
    result, lines = traced(happy(), tmp_path)
    assert result is not None
    text = "\n".join(lines)
    assert "searching for ['Path of Exile 2']" in text
    assert "searched 'Path of Exile 2': 2 result(s) (Path of Exile 2, Path of Exile)" in text
    assert f"matched Path of Exile 2 (app {APP})" in text and "is a game by Grinding Gear Games" in text
    assert f"tried {HERO}: 200 image/jpeg" in text and "too thin for a 16:9 crop" in text
    assert "(1600x900," in lines[-1] and lines[-1].startswith("steam: Path of Exile 2")


def test_the_trace_says_why_a_lookup_found_nothing(tmp_path):
    none = Fake({search_url("Path of Exile 2"): search_json(), search_url("Path of Exile"): search_json()})
    assert "no game in the headline" in traced(none, tmp_path)[1][-1]
    dlc = happy()
    dlc.routes[steam.DETAILS_URL.format(app_id=APP)] = details_json(type="dlc")
    assert "is not a game that may be shown" in traced(dlc, tmp_path)[1][-1]
    bad = happy()
    bad.routes[HERO] = (404, "", b"")
    bad.routes[SHOT] = (404, "", b"")
    lines = traced(bad, tmp_path)[1]
    assert f"tried {HERO}: 404 -" in "\n".join(lines) and "no usable picture for Path of Exile 2" in lines[-1]
    narrow = happy()
    narrow.routes[HERO] = (200, "image/jpeg", jpg(600, 200))
    assert "that picture is unusable" in "\n".join(traced(narrow, tmp_path)[1])


def test_the_trace_reports_a_network_problem(tmp_path):
    down = Fake({search_url("Path of Exile 2"): steam.SteamError("could not reach Steam: timed out")})
    assert traced(down, tmp_path)[1][-1] == "steam: could not reach Steam: timed out"


def test_without_a_trace_the_steps_go_to_the_pipeline_log(tmp_path, caplog):
    import logging

    with caplog.at_level(logging.INFO, logger="gamersxpress.pipeline.steam"):
        find(happy(), tmp_path)
    assert any("steam: matched Path of Exile 2" in message for message in caplog.messages)


def run_check(tmp_path, capsys, fake, *extra, headline=TITLE):
    code = steam.main(["check", headline, "--out", str(tmp_path / "out"), *extra], fetch=fake)
    return code, capsys.readouterr().out


def test_the_check_command_reports_a_working_lookup_and_saves_the_picture(tmp_path, capsys):
    code, out = run_check(tmp_path, capsys, happy(), "--entity", "Path of Exile 2")
    assert code == 0 and out.rstrip().endswith("RESULT: working")
    assert "hero check: passed" in out and '"license": "Steam store"' in out and f"matched Path of Exile 2 (app {APP})" in out
    assert (tmp_path / "out" / "images" / "steam-check.webp").is_file()


def test_the_check_command_exits_1_when_there_is_no_picture_for_the_headline(tmp_path, capsys):
    code, out = run_check(tmp_path, capsys, Fake({}), headline="Nintendo has no plans for another price hike")
    assert code == 1 and "RESULT: no picture for this headline" in out


def test_the_check_command_exits_2_when_steam_cannot_be_reached(tmp_path, capsys):
    down = Fake({search_url("Path of Exile 2"): steam.SteamError("could not reach Steam: no route")})
    code, out = run_check(tmp_path, capsys, down)
    assert code == 2 and "RESULT: Steam could not be reached" in out


def test_the_check_command_works_even_when_the_pipeline_switch_is_off(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(steam, "load_steam_config", lambda path=None: {**steam.DEFAULTS, "enabled": False})
    assert run_check(tmp_path, capsys, happy())[0] == 0


def test_the_check_command_fails_the_run_when_the_hero_would_not_pass_the_publish_check(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(steam.images_stage, "hero_failures", lambda hero, public_dir=None, settings=None: ["hero.alt is too short"])
    code, out = run_check(tmp_path, capsys, happy())
    assert code == 1 and "hero check FAILED: hero.alt is too short" in out


def test_the_command_is_runnable_as_a_module():
    import subprocess
    import sys
    from pathlib import Path

    root = Path(steam.__file__).resolve().parent.parent
    result = subprocess.run([sys.executable, "-m", "pipeline.steam", "check", "--help"], cwd=root, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and "headline" in result.stdout


# --- an earlier game is never used for a sequel's story --------------------------------------------------


@pytest.mark.parametrize("title,name", [
    ("Alan Wake 3 announced for 2027", "Alan Wake"),
    ("Dragon's Dogma 2 adds a collaboration", "Dragon's Dogma"),
    ("Final Fantasy VII Rebirth gets a PC date", "Final Fantasy"),
    ("Hades II leaves early access", "Hades"),
    ("Resident Evil 9 shows gameplay", "Resident Evil"),
])
def test_a_game_whose_name_is_only_the_start_of_a_longer_title_is_not_matched(title, name):
    assert steam.match_game([{"id": 1, "name": name}], title, [name]) is None


def test_the_sequel_itself_still_matches_and_so_does_the_game_when_it_is_the_subject():
    assert steam.match_game([{"id": 1, "name": "Alan Wake"}, {"id": 2, "name": "Alan Wake 3"}], "Alan Wake 3 announced for 2027")["id"] == 2
    assert steam.match_game([{"id": 1, "name": "Alan Wake"}], "Alan Wake gets a new update on Steam")["id"] == 1
    assert steam.match_game([{"id": 1, "name": "Alan Wake"}], "Alan Wake: the remedy for fans", ["Alan Wake"])["id"] == 1


def test_a_story_about_a_sequel_steam_does_not_have_gets_no_hero(tmp_path):
    fake = Fake({
        search_url("Alan Wake 3"): search_json((5, "Alan Wake")),
        search_url("Alan Wake"): search_json((5, "Alan Wake")),
        steam.DETAILS_URL.format(app_id=5): details_json(5, name="Alan Wake"),
        steam.LIBRARY_HERO_URL.format(app_id=5): (200, "image/jpeg", jpg()),
    })
    assert find(fake, tmp_path, title="Alan Wake 3 announced for 2027", entities=["Alan Wake 3"]) is None
    assert not any("appdetails" in url for url in fake.calls)


# --- a Windows console that cannot show a character in a game name ---------------------------------------------------------

import sys as _sys  # noqa: E402

HANGUL = "\ud55c\uad6d\uc5b4"


def test_the_steam_check_command_finishes_on_a_legacy_console_when_a_game_name_has_unencodable_characters(tmp_path, monkeypatch):
    buffer = io.BytesIO()
    monkeypatch.setattr(_sys, "stdout", io.TextIOWrapper(buffer, encoding="cp932", errors="strict", write_through=True))
    name = f"Path of Exile 2 {HANGUL}"
    fake = Fake({
        search_url("Path of Exile 2"): search_json((APP, name)),
        steam.DETAILS_URL.format(app_id=APP): details_json(name=name),
        HERO: (200, "image/jpeg", jpg()),
    })
    code = steam.main(["check", f"Path of Exile 2 {HANGUL} launches", "--entity", "Path of Exile 2", "--out", str(tmp_path / "out")], fetch=fake)
    output = buffer.getvalue().decode("cp932")
    assert code == 0 and output.rstrip().endswith("RESULT: working") and "Path of Exile 2 ???" in output


def test_a_failing_trace_does_not_turn_a_found_steam_picture_into_none(tmp_path):
    def broken(message):
        raise UnicodeEncodeError("cp932", HANGUL, 0, 1, "illegal multibyte sequence")

    result = steam.find_hero(title=TITLE, entities=ENTITIES, slug="poe-2", public_dir=tmp_path, fetch=happy(), trace=broken)
    assert result is not None and images.hero_failures(result["hero"], tmp_path) == []

    down = Fake({search_url("Path of Exile 2"): steam.SteamError("could not reach Steam")})
    assert steam.find_hero(title=TITLE, entities=ENTITIES, slug="x", public_dir=tmp_path, fetch=down, trace=broken) is None


def test_the_saved_path_line_survives_a_folder_name_the_console_cannot_show(tmp_path, monkeypatch):
    buffer = io.BytesIO()
    monkeypatch.setattr(_sys, "stdout", io.TextIOWrapper(buffer, encoding="cp932", errors="strict", write_through=True))
    out = tmp_path / f"out {HANGUL}"
    code = steam.main(["check", TITLE, "--entity", "Path of Exile 2", "--out", str(out)], fetch=happy())
    output = buffer.getvalue().decode("cp932")
    assert code == 0 and "saved: " in output and "out ???" in output


# --- the shape of a Steam picture ---------------------------------------------------------------------------------------------


def test_an_absurdly_tall_picture_is_skipped_for_the_next_candidate(tmp_path):
    fake = happy()
    fake.routes[HERO] = (200, "image/jpeg", jpg(900, 2400))
    result = find(fake, tmp_path)
    assert result["hero"]["height"] == 900 and SHOT in fake.calls


def test_when_every_picture_is_an_absurd_shape_there_is_no_hero_and_the_trace_says_why(tmp_path):
    fake = happy()
    fake.routes[HERO] = (200, "image/jpeg", jpg(900, 2400))
    fake.routes[SHOT] = (200, "image/jpeg", jpg(1000, 2600))
    lines = []
    assert steam.find_hero(title=TITLE, entities=ENTITIES, slug="p", public_dir=tmp_path, fetch=fake, trace=lines.append) is None
    assert any("that picture is unusable" in line and "too tall and narrow" in line for line in lines) and not (tmp_path / "images").exists()


def test_an_ordinary_portrait_screenshot_is_accepted_and_scaled(tmp_path):
    fake = happy()
    fake.routes[HERO] = (404, "", b"")
    fake.routes[SHOT] = (200, "image/jpeg", jpg(1080, 1920))
    result = find(fake, tmp_path)
    assert (result["hero"]["width"], result["hero"]["height"]) == (900, 1600) and images.hero_failures(result["hero"], tmp_path) == []


def test_the_wide_steam_library_art_is_inside_the_allowed_shape(tmp_path):
    assert images.aspect_problem(1920, 620) is None      # about 3.1 : 1


# --- a headline about a series, not one game ("the next Halo game") ---------------------------------------------

HALO_TITLE = "Activision reveals Methodical Games is making the next Halo game"
HALO_ENTITIES = ["Activision", "Microsoft", "Xbox", "Halo", "Methodical", "Games", "Game"]
MCC = 976730


def test_the_series_is_searched_first_and_filler_words_are_never_searched():
    # December 2026: the three searches were "Activision", "Methodical" and "Games", and Halo was never looked up
    terms = steam.search_terms(HALO_TITLE, HALO_ENTITIES, 3)
    assert terms[0] == "Halo"
    assert not {"games", "game"} & {t.lower() for t in terms}


def test_a_series_headline_gets_the_series_main_game_from_steam(tmp_path):
    hero_url = steam.LIBRARY_HERO_URL.format(app_id=MCC)
    fake = Fake({
        search_url("Halo"): search_json((MCC, "Halo: The Master Chief Collection"), (1240440, "Halo Infinite")),
        **{search_url(term): search_json() for term in ("Activision", "Methodical", "Microsoft", "Xbox")},
        steam.DETAILS_URL.format(app_id=MCC): details_json(MCC, name="Halo: The Master Chief Collection",
                                                           publishers=["Xbox Game Studios"]),
        hero_url: (200, "image/jpeg", jpg()),
    })
    result = steam.find_hero(title=HALO_TITLE, entities=HALO_ENTITIES, slug="halo", public_dir=tmp_path, fetch=fake)
    assert result["app_id"] == MCC and result["hero"]["license"] == "Steam store"
    assert result["hero"]["alt"] == "Key art for Halo: The Master Chief Collection from its Steam store page"


def test_a_company_name_followed_by_games_is_not_a_series():
    assert steam.series_names("Epic Games announces a new store", ["Epic"]) == []
    assert steam.series_names("Activision reveals the next Halo game", ["Activision", "Halo"]) == ["Halo"]


def test_an_exact_game_in_the_headline_still_wins_over_the_series(tmp_path):
    title = "Halo Infinite gets a new game mode"
    fake = Fake({
        search_url("Halo Infinite"): search_json((1240440, "Halo Infinite")),
        steam.DETAILS_URL.format(app_id=1240440): details_json(1240440, name="Halo Infinite"),
        steam.LIBRARY_HERO_URL.format(app_id=1240440): (200, "image/jpeg", jpg()),
    })
    result = steam.find_hero(title=title, entities=["Halo Infinite"], slug="hi", public_dir=tmp_path, fetch=fake)
    assert result["app_id"] == 1240440


def test_a_series_match_needs_a_longer_name_that_starts_with_the_series():
    items = [{"id": 1, "name": "Haloween Party"}, {"id": 2, "name": "Halo"}, {"id": 3, "name": "Halo Wars 2"}]
    assert steam.series_match(items, "Halo")["id"] == 3
    assert steam.series_match([{"id": 1, "name": "Steamworld Dig"}], "Steam") is None


# --- a numbered sequel not on Steam yet ("Wolfenstein 3") gets an earlier game of its series ------------------------

def test_sequel_stem_drops_the_number():
    assert steam.sequel_stem("Wolfenstein 3") == "Wolfenstein"
    assert steam.sequel_stem("Final Fantasy XVI") is None or steam.sequel_stem("Final Fantasy VII") == "Final Fantasy"
    assert steam.sequel_stem("Halo") is None and steam.sequel_stem("") is None


def test_a_sequel_not_on_steam_gets_an_earlier_game_and_says_so(tmp_path):
    w2 = 612880
    fake = Fake({
        search_url("Wolfenstein 3"): search_json((2270, "Wolfenstein 3D")),
        search_url("Microsoft"): search_json(),
        search_url("Wolfenstein"): search_json((w2, "Wolfenstein II: The New Colossus"), (2270, "Wolfenstein 3D")),
        steam.DETAILS_URL.format(app_id=w2): details_json(w2, name="Wolfenstein II: The New Colossus",
                                                          developers=["MachineGames"]),
        steam.LIBRARY_HERO_URL.format(app_id=w2): (200, "image/jpeg", jpg()),
    })
    result = steam.find_hero(title="Microsoft announces Wolfenstein 3 and updates",
                             entities=["Wolfenstein 3", "Microsoft"], slug="w3", public_dir=tmp_path, fetch=fake)
    assert result["app_id"] == w2  # not the 1992 Wolfenstein 3D that "Wolfenstein 3" ranks first
    assert result["hero"]["alt"] == ("Key art for Wolfenstein II: The New Colossus, an earlier game in the series, "
                                     "from its Steam store page")


def test_a_headline_without_a_numbered_game_gets_no_earlier_game(tmp_path):
    fake = Fake({search_url("Valve"): search_json(), search_url("Steam Next Fest"): search_json()})
    result = steam.find_hero(title="Valve cancels February 2027 Steam Next Fest", entities=["Valve", "Steam Next Fest"],
                             slug="v", public_dir=tmp_path, fetch=fake)
    assert result is None


# --- "Mortal Shell 2" in a headline is "Mortal Shell II" on Steam (2026-12-26) ------------------------

@pytest.mark.parametrize("store_name, title, matches", [
    ("Mortal Shell II", "Mortal Shell 2 surpasses one million copies sold", True),
    ("Mortal Shell 2", "Mortal Shell II surpasses one million copies sold", True),
    ("Street Fighter V", "Street Fighter 5 gets a patch", True),
    ("Mortal Shell II", "Mortal Shell 3 announced", False),
    ("Mortal Shell", "Mortal Shell II surpasses one million copies sold", False),
    ("Mega Man X", "Mega Man 10 gets a patch", False),
])
def test_roman_and_digit_sequel_numbers_are_the_same_game(store_name, title, matches):
    assert (steam.match_game([{"id": 1, "name": store_name}], title) is not None) is matches


@pytest.mark.parametrize("store_name, title, term", [
    ("Mortal Shell II", "Mortal Shell 2 surpasses one million copies sold", "Mortal Shell 2"),
    ("Wolfenstein II: The New Colossus", "Wolfenstein 2 gets a patch", "Wolfenstein 2"),
])
def test_the_same_sequel_is_not_captioned_as_an_earlier_game(tmp_path, store_name, title, term):
    fake = Fake({
        search_url(term): search_json((7, store_name)),
        search_url(term[:-2]): search_json((7, store_name)),
        steam.DETAILS_URL.format(app_id=7): details_json(7, name=store_name, developers=["Dev"]),
        steam.LIBRARY_HERO_URL.format(app_id=7): (200, "image/jpeg", jpg()),
    })
    result = steam.find_hero(title=title, entities=[term], slug="s", public_dir=tmp_path, fetch=fake)
    assert result["hero"]["alt"] == f"Key art for {store_name} from its Steam store page"


def test_a_series_word_shared_with_another_game_uses_the_headlines_company(tmp_path):
    # 2026-12-27: "Desert" matched "Desert Stalker", an unrelated game
    title = "Pearl Abyss is developing a brand new Desert series MMO"
    fake = Fake({
        search_url("Desert"): search_json((1, "Desert Stalker"), (2, "Crimson Desert")),
        search_url("Pearl Abyss"): search_json(),
        steam.DETAILS_URL.format(app_id=1): details_json(1, name="Desert Stalker", developers=["Zetan"], publishers=["Zetan"]),
        steam.DETAILS_URL.format(app_id=2): details_json(2, name="Crimson Desert", developers=["Pearl Abyss"]),
        steam.LIBRARY_HERO_URL.format(app_id=2): (200, "image/jpeg", jpg()),
    })
    result = steam.find_hero(title=title, entities=["Pearl Abyss", "Desert"], slug="d", public_dir=tmp_path, fetch=fake)
    assert result["app_id"] == 2


def test_a_movie_of_a_game_is_searched_by_the_games_name():
    terms = steam.search_terms("Xbox announces a Halo Movie and Warcraft TV show in development", ["Xbox"], 3)
    assert terms[0] == "Halo" and "Warcraft" in terms
