import io
import json

from PIL import Image

import official

OFFICIAL = [["nintendo"], ["nintendo", "of", "america"], ["level", "5"], ["level5ch"]]
OUTLETS = ["Nintendo Life", "Siliconera", "Polygon"]
TITLE = "Nintendo announces Kirby and the World Beyond for release"


def jpeg(width=1280, height=720):
    buffer = io.BytesIO()
    image = Image.new("RGB", (width, height), (200, 80, 40))
    image.paste((240, 240, 240), (0, 0, width // 2, height // 2))  # a white block: a single flat colour would be refused as a blank picture
    image.save(buffer, "JPEG")
    return buffer.getvalue()


def fake_fetch(records, thumbs=None):
    calls = []

    def fetch(url):
        calls.append(url)
        if url.startswith(official.OEMBED_URL):
            for video, record in records.items():
                if video in url:
                    return 200, "application/json", json.dumps(record).encode()
            return 404, "", b""
        for video, body in (thumbs or {}).items():
            if f"/vi/{video}/" in url:
                return 200, "image/jpeg", body
        return 404, "", b""

    fetch.calls = calls
    return fetch


def find(tmp_path, videos, fetch):
    return official.find_hero(
        title=TITLE, entities=["Nintendo", "Kirby", "World Beyond"], slug="kirby", public_dir=tmp_path,
        videos=videos, outlets=OUTLETS, fetch=fetch, official=OFFICIAL,
    )


def test_page_video_ids_are_found_in_order_without_repeats():
    html = (
        '<iframe src="https://www.youtube.com/embed/o0PrjF7u8ow?rel=0"></iframe>'
        '<a href="https://youtu.be/05NO-uddUNA">trailer</a>'
        '<a href="https://www.youtube.com/watch?v=o0PrjF7u8ow">again</a>'
        '<a href="https://www.youtube-nocookie.com/embed/abcdefghijk">x</a>'
    )
    assert official.youtube_ids(html) == ["o0PrjF7u8ow", "05NO-uddUNA", "abcdefghijk"]
    assert official.youtube_ids("no videos here") == []


def test_the_publishers_trailer_gives_the_picture_credited_to_the_channel(tmp_path):
    # 2026-12-02: Kirby got a protest photo from Commons; its source embeds Nintendo's trailer.
    fetch = fake_fetch(
        {"o0PrjF7u8ow": {"author_name": "Nintendo of America",
                          "title": "Kirby and the World Beyond – Pre-Order Trailer – Nintendo Switch 2"}},
        {"o0PrjF7u8ow": jpeg()},
    )
    result = find(tmp_path, ["o0PrjF7u8ow"], fetch)
    hero = result["hero"]
    assert hero["credit"] == "Nintendo of America"
    assert hero["license"] == official.LICENSE
    assert hero["sourceUrl"] == "https://www.youtube.com/watch?v=o0PrjF7u8ow"
    assert (hero["width"], hero["height"]) == (1280, 720)
    assert (tmp_path / "images" / "kirby.webp").is_file()


def test_an_outlet_channel_is_never_used_even_when_it_names_the_publisher(tmp_path):
    fetch = fake_fetch(
        {"aaaaaaaaaaa": {"author_name": "Nintendo Life", "title": "Kirby and the World Beyond hands-on"}},
        {"aaaaaaaaaaa": jpeg()},
    )
    assert find(tmp_path, ["aaaaaaaaaaa"], fetch) is None


def test_an_unknown_channel_is_never_used(tmp_path):
    fetch = fake_fetch(
        {"bbbbbbbbbbb": {"author_name": "GameXplain", "title": "Kirby and the World Beyond trailer analysis"}},
        {"bbbbbbbbbbb": jpeg()},
    )
    assert find(tmp_path, ["bbbbbbbbbbb"], fetch) is None


def test_a_trailer_for_another_game_is_never_used(tmp_path):
    # 2026-12-02: Level-5's video on the Princess Kaguya story was for New World of Steam.
    fetch = fake_fetch(
        {"05NO-uddUNA": {"author_name": "LEVEL5ch【公式】", "title": "Professor Layton and the New World of Steam event"}},
        {"05NO-uddUNA": jpeg()},
    )
    result = official.find_hero(
        title="Level-5 announces Professor Layton and the Princess Kaguya of", entities=[], slug="layton",
        public_dir=tmp_path, videos=["05NO-uddUNA"], outlets=OUTLETS, fetch=fetch, official=OFFICIAL,
    )
    assert result is None


def test_a_small_or_missing_thumbnail_gives_no_picture(tmp_path):
    record = {"o0PrjF7u8ow": {"author_name": "Nintendo", "title": "Kirby and the World Beyond trailer"}}
    assert find(tmp_path, ["o0PrjF7u8ow"], fake_fetch(record)) is None
    assert find(tmp_path, ["o0PrjF7u8ow"], fake_fetch(record, {"o0PrjF7u8ow": jpeg(640, 360)})) is None


def test_the_second_video_is_tried_when_the_first_does_not_qualify(tmp_path):
    fetch = fake_fetch(
        {
            "bbbbbbbbbbb": {"author_name": "IGN", "title": "Kirby and the World Beyond review"},
            "o0PrjF7u8ow": {"author_name": "Nintendo", "title": "Kirby and the World Beyond – Overview Trailer"},
        },
        {"bbbbbbbbbbb": jpeg(), "o0PrjF7u8ow": jpeg()},
    )
    assert find(tmp_path, ["bbbbbbbbbbb", "o0PrjF7u8ow"], fetch)["hero"]["credit"] == "Nintendo"


def test_only_youtube_oembed_and_thumbnail_links_are_fetched():
    assert official.allowed_url("https://www.youtube.com/oembed?format=json&url=x")
    assert official.allowed_url("https://i.ytimg.com/vi/o0PrjF7u8ow/maxresdefault.jpg")
    assert not official.allowed_url("https://siliconera.com/some-picture.jpg")
    assert not official.allowed_url("http://i.ytimg.com/vi/x/maxresdefault.jpg")


def test_known_publishers_come_from_the_organization_list():
    names = official.load_official_names()
    assert ["nintendo"] in names and ["level", "5"] in names and ["level5ch"] in names


# --- searching YouTube when the sources embed no trailer ---------------------------------------------------------------

def search_fetch(results, records, thumbs):
    """A fetch that answers the YouTube search with ``results`` (phrase -> ids), then oEmbed and thumbnails."""
    inner = fake_fetch(records, thumbs)

    def fetch(url):
        if url.startswith(official.SEARCH_URL):
            fetch.searches.append(url)
            query = dict(official.urllib.parse.parse_qsl(url[len(official.SEARCH_URL):]))
            ids = results.get(query["q"], [])
            return 200, "application/json", json.dumps({"items": [{"id": {"videoId": v}} for v in ids]}).encode()
        return inner(url)

    fetch.searches = []
    return fetch


def search(tmp_path, fetch, key="test-key", title=TITLE, entities=("Nintendo", "Kirby", "World Beyond")):
    return official.search_hero(
        title=title, entities=list(entities), slug="kirby", public_dir=tmp_path, outlets=OUTLETS,
        fetch=fetch, key=key, official=OFFICIAL,
    )


def test_a_searched_publisher_trailer_is_used(tmp_path):
    fetch = search_fetch(
        {"Kirby and the World Beyond trailer": ["fanUpload01", "nintendoTr1"]},
        {"fanUpload01": {"author_name": "Nintendo Life", "title": "Kirby and the World Beyond trailer"},
         "nintendoTr1": {"author_name": "Nintendo of America", "title": "Kirby and the World Beyond – Announcement Trailer"}},
        {"nintendoTr1": jpeg()},
    )
    found = search(tmp_path, fetch)
    assert found["video"] == "nintendoTr1"
    assert found["hero"]["credit"] == "Nintendo of America" and found["hero"]["license"] == official.LICENSE
    assert (tmp_path / "images" / "kirby.webp").is_file()


def test_no_search_without_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv(official.API_KEY_ENV, raising=False)
    fetch = search_fetch({}, {}, {})
    assert search(tmp_path, fetch, key=None) is None
    assert fetch.searches == []


def test_searched_videos_still_need_a_publisher_and_the_game(tmp_path):
    fetch = search_fetch(
        {"Kirby and the World Beyond trailer": ["outletVid01", "otherGame01"]},
        {"outletVid01": {"author_name": "Polygon", "title": "Kirby and the World Beyond trailer"},
         "otherGame01": {"author_name": "Nintendo", "title": "Kirby Air Riders – Overview"}},
        {"outletVid01": jpeg(), "otherGame01": jpeg()},
    )
    assert search(tmp_path, fetch) is None
    assert not (tmp_path / "images" / "kirby.webp").exists()


def test_searches_are_capped_and_a_failure_is_no_picture(tmp_path):
    def broken(url):
        broken.calls += 1
        return 403, "", b""

    broken.calls = 0
    assert search(tmp_path, broken) is None
    assert broken.calls == 1  # the error stops the step; nothing else is tried


def test_the_key_never_appears_in_messages():
    assert official.redact(official.SEARCH_URL + "q=x&key=SECRET123&type=video") == official.SEARCH_URL + "q=x&key=***&type=video"
    assert official.allowed_url(official.SEARCH_URL + "q=x")
    assert not official.allowed_url("https://www.googleapis.com/drive/v3/files")


def test_a_direct_story_also_searches_the_games_own_name():
    import images

    assert images.base_game_name("Metroid Ravenous Direct") == "Metroid Ravenous"
    assert images.base_game_name("Nintendo Direct") == ""  # one word is never searched alone
