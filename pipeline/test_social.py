import datetime as dt
import json
from types import SimpleNamespace

import pytest

import social

ARTICLE = """---
title: IO Interactive announces sequel to 007 First Light
description: IO Interactive and Amazon MGM Studios announced a sequel to 007 First Light, with Patrick Gibson returning to play James Bond.
pubDate: 2026-12-20 09:08:00+00:00
---

IO Interactive and Amazon MGM Studios announced on December 18, 2026 that James Bond will return in a sequel to [007 First Light](/news/007-first-light/). IO Interactive will once again develop and publish the game, which reportedly sold 2 million copies. NVIDIA was not involved.
"""

GOOD = {
    "x_post": "IO Interactive and Amazon MGM Studios announced a sequel to 007 First Light, with Patrick Gibson returning as James Bond. #007FirstLight",
    "x_reply": "Who is making it and when it was announced:",
    "reddit_bullets": [
        "IO Interactive and Amazon MGM Studios announced a sequel to 007 First Light.",
        "Patrick Gibson returns to play James Bond in the sequel.",
        "The first game reportedly sold 2 million copies, and IO Interactive will develop and publish the sequel.",
    ],
}
URL = "https://gamersxpress.com/news/io-sequel/"
NOW = dt.datetime(2026, 12, 20, 9, 10, tzinfo=dt.timezone.utc)


def drafts(**changes):
    return {**GOOD, **changes}


def test_good_drafts_pass():
    assert social.validate(GOOD, ARTICLE) == []


def test_the_prompt_gets_the_article_as_plain_text_without_links_or_front_matter_noise():
    prompt = social.build_prompt(ARTICLE)
    assert "Title: IO Interactive announces sequel" in prompt
    assert "sequel to 007 First Light. IO" in prompt and "/news/007-first-light/" not in prompt
    assert "pubDate" not in prompt and "{{article}}" not in prompt


def test_a_template_without_the_article_placeholder_is_an_error():
    with pytest.raises(ValueError, match="placeholder"):
        social.build_prompt(ARTICLE, template="no placeholder")


@pytest.mark.parametrize(
    "change, problem",
    [
        ({"x_post": "x" * 261}, "x_post has 261 characters"),
        ({"x_post": ""}, "x_post is empty"),
        ({"x_reply": "y" * 201}, "x_reply has 201 characters"),
        ({"reddit_bullets": GOOD["reddit_bullets"][:2]}, "reddit_bullets must be a list of 3"),
        ({"reddit_bullets": [*GOOD["reddit_bullets"][:2], "Too short."]}, "bullet 3 has 10 characters"),
        ({"x_post": "IO Interactive announced a sequel: https://gamersxpress.com/news/io"}, "contains a link"),
        ({"x_post": "IO Interactive announced a sequel, see gamersxpress.com"}, "contains a link"),
        ({"x_reply": "Ask @IOInteractive about the sequel"}, "@-mention"),
        ({"x_post": "IO Interactive announced a sequel to 007 First Light \U0001F525"}, "emoji"),
        ({"x_post": "Breaking: IO Interactive announced a sequel to 007 First Light"}, "clickbait ('breaking')"),
        ({"x_post": "IO Interactive finally announced a sequel to 007 First Light"}, "clickbait ('finally')"),
        ({"x_post": "IO Interactive announced a sequel to 007 First Light!!"}, "more than one exclamation"),
        ({"x_post": "IO Interactive announced a SEQUEL to 007 First Light"}, "all caps (SEQUEL)"),
        ({"x_post": "#Bond #James #IOI sequel to 007 First Light announced"}, "more than 2 hashtags"),
        ({"x_reply": "More on the sequel #007"}, "x_reply has a hashtag"),
        ({"x_post": "IO Interactive announced\na sequel"}, "more than one line"),
    ],
)
def test_style_and_length_rules(change, problem):
    problems = social.validate(drafts(**change), ARTICLE)
    assert any(problem in p for p in problems), problems


@pytest.mark.parametrize(
    "x_post, problem",
    [
        ("IO Interactive will release the sequel in 2028.", "number '2028'"),
        ("The first game sold 3 million copies, says IO Interactive.", "number '3'"),
        ("Daniel Craig returns for the sequel to 007 First Light.", "name 'Craig'"),
        ("The sequel is coming to the PS6, IO Interactive said.", "name 'PS6'"),
        ('IO Interactive said the sequel is "bigger than ever".', "quotation 'bigger than ever'"),
        ("IO Interactive plans a March reveal for the sequel.", "month 'march'"),
        ("IO Interactive confirmed the sequel to 007 First Light.", "'confirmed'"),
        ("IO Interactive announced a sequel to 007 First Light. #Hitman", "hashtag #Hitman"),
    ],
)
def test_anything_the_article_does_not_say_is_refused(x_post, problem):
    problems = social.validate(drafts(x_post=x_post), ARTICLE)
    assert any(problem in p for p in problems), problems


def test_what_the_article_does_say_passes_whatever_its_form():
    post = "IO Interactive's sequel was announced on December 18, 2026. NVIDIA was not involved; the first game reportedly sold 2 million copies."
    assert social.validate(drafts(x_post=post), ARTICLE) == []


def test_a_draft_that_is_not_an_object_is_refused():
    assert social.validate(["x"], ARTICLE) == ["drafts are not a JSON object"]


def test_code_adds_the_url_and_the_reddit_title():
    record = social.assemble(
        {**GOOD, "reddit_bullets": ["- " + b for b in GOOD["reddit_bullets"]]},
        slug="io-sequel", title="IO Interactive announces sequel", url=URL, model="m", family="anthropic", now=NOW,
    )
    assert record["x_reply"] == f"{GOOD['x_reply']}\n{URL}"
    assert record["reddit_title"] == "IO Interactive announces sequel"
    assert record["reddit_body"].startswith(f"- {GOOD['reddit_bullets'][0]}\n- ")
    assert record["reddit_body"].endswith(f"\n\nFull story: {URL}")
    assert URL not in record["x_post"]


def fake_generate(value, calls=None):
    def generate(role, prompt, json_schema=None, **kwargs):
        if calls is not None:
            calls.append((role, prompt, json_schema))
        return SimpleNamespace(value=value, model="claude-haiku-5-5", family="anthropic")
    return generate


def test_make_drafts_uses_one_writer_call_with_the_schema_and_saves(tmp_path):
    calls = []
    record = social.make_drafts(ARTICLE, slug="io-sequel", title="T", url=URL, generate=fake_generate(GOOD, calls), now=NOW)
    assert [(role, schema) for role, _, schema in calls] == [("writer", social.SCHEMA)]
    assert record["model"] == "claude-haiku-5-5"
    path = social.save(record, tmp_path / "social")
    assert path.name == "io-sequel.json"
    assert social.load(path) == json.loads(path.read_text(encoding="utf-8"))


def test_refused_drafts_raise_and_name_every_problem():
    with pytest.raises(social.SocialError, match="number '2028'"):
        social.make_drafts(
            ARTICLE, slug="io-sequel", title="T", url=URL,
            generate=fake_generate(drafts(x_post="Out in 2028.")), now=NOW,
        )


def test_load_returns_none_for_a_missing_broken_or_incomplete_file(tmp_path):
    assert social.load(tmp_path / "missing.json") is None
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    assert social.load(tmp_path / "broken.json") is None
    (tmp_path / "partial.json").write_text('{"x_post": "a"}', encoding="utf-8")
    assert social.load(tmp_path / "partial.json") is None


def test_the_real_prompt_file_has_the_placeholder():
    assert social.ARTICLE_TOKEN in social.DEFAULT_PROMPT_PATH.read_text(encoding="utf-8")


def test_a_letter_inside_a_token_is_not_a_name():
    # Regression (2026-12-20 trial on the Metroid Ravenous article): "2D" was read as the name "D".
    article = ARTICLE.replace("NVIDIA was not involved.", "Nintendo will also show 2D Metroid games and the 3DS classics.")
    post = "Nintendo will show 2D Metroid games and the 3DS classics, IO Interactive aside."
    assert social.validate(drafts(x_post=post), article) == []
