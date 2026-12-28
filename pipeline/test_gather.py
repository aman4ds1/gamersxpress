import datetime as dt
import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import gather
import ingest

NOW = dt.datetime(2026, 10, 9, 12, 0, 0, tzinfo=dt.timezone.utc)

PAGE = "<html><body><article><h1>Headline</h1><p>" + ("article body. " * 40) + "</p></article></body></html>"


def cluster(items):
    return {"id": "story-1", "title": "Story", "items": items}


def item(id=1, link="https://a.example/1", name="Source A", tier=1, owner="co-a", region="us", published=None, fetchable=True):
    return {"link": link, "source_name": name, "tier": tier, "owner": owner, "region": region, "published": published, "id": id, "fetchable": fetchable}


def always_true(_url):
    return True


def always_false(_url):
    return False


def run_gather(tmp_path, *, items=None, fetcher=None, extractor=None, robots_call=True, **kwargs):
    fetcher = fetcher or (lambda url: None)
    return gather.gather(
        cluster(items or [item()]),
        output_dir=tmp_path,
        now=NOW,
        fetcher=fetcher,
        extractor=extractor or (lambda html: html),
        robots_call=always_true if robots_call is True else robots_call,
        delay=0,
        **kwargs,
    )


def test_gather_fetches_and_extracts_full_texts(tmp_path):
    fetched = {}

    def fetcher(url):
        fetched[url] = True
        return f"<html>{url}</html>"

    result = run_gather(
        tmp_path,
        items=[
            item(1, "https://a.example/1", "Alpha", 1, "co-a", "us"),
            item(2, "https://b.example/2", "Beta", 2, "co-b", "uk"),
        ],
        fetcher=fetcher,
        extractor=lambda html: f"full text of {html}",
    )
    assert result["id"] == "story-1"
    assert fetched == {"https://a.example/1": True, "https://b.example/2": True}
    by_link = {s["link"]: s for s in result["sources"]}
    assert by_link["https://a.example/1"]["status"] == "ok"
    assert by_link["https://b.example/2"]["text"] == "full text of <html>https://b.example/2</html>"


def test_gather_writes_json_per_cluster(tmp_path):
    run_gather(tmp_path, fetcher=lambda url: "<html>body</html>", extractor=lambda html: "text")
    written = json.loads((tmp_path / "story-1.json").read_text(encoding="utf-8"))
    assert written["id"] == "story-1"
    assert written["gathered_at"] == NOW.isoformat()
    assert written["sources"][0]["text"] == "text"


def test_gather_respects_robots_and_skips_fetch(tmp_path):
    calls = []

    def fetcher(url):
        calls.append(url)
        return "<html>nope</html>"

    def allowed(url):
        return url != "https://b.example/2"

    result = run_gather(
        tmp_path,
        items=[item(1), item(2, "https://b.example/2")],
        fetcher=fetcher,
        robots_call=allowed,
    )
    by_link = {s["link"]: s for s in result["sources"]}
    assert by_link["https://a.example/1"]["status"] == "ok"
    assert by_link["https://b.example/2"]["status"] == "denied-robots"
    assert by_link["https://b.example/2"]["error"] == "disallowed by robots.txt"
    assert by_link["https://b.example/2"]["text"] == ""
    assert calls == ["https://a.example/1"]


def test_gather_fetch_error_does_not_crash(tmp_path):
    def broken(url):
        raise ConnectionError("boom")

    result = run_gather(tmp_path, fetcher=broken)
    assert result["sources"][0]["status"] == "fetch-error"
    assert result["sources"][0]["error"] == "boom"


def test_gather_empty_body_and_empty_text(tmp_path):
    result = run_gather(tmp_path, id="no-body", fetcher=lambda url: None)
    assert result["sources"][0]["status"] == "fetch-error"
    assert result["sources"][0]["error"] == "no response body"

    result = run_gather(tmp_path, id="no-text", fetcher=lambda url: "<html>x</html>", extractor=lambda html: None)
    assert result["sources"][0]["status"] == "empty"


def test_gather_preserves_source_metadata(tmp_path):
    result = run_gather(
        tmp_path,
        items=[item(published="2026-10-07T17:00:00+00:00")],
        fetcher=lambda url: "<html>x</html>",
        extractor=lambda html: "text",
    )
    source = result["sources"][0]
    assert source["tier"] == 1
    assert source["owner"] == "co-a"
    assert source["region"] == "us"
    assert source["source_name"] == "Source A"
    assert source["published"] == "2026-10-07T17:00:00+00:00"


def test_gather_reuses_file_when_fingerprint_matches(tmp_path):
    calls = []

    def fetcher(url):
        calls.append(url)
        return "<html>body</html>"

    first = run_gather(tmp_path, fetcher=fetcher, extractor=lambda html: "text")
    assert calls == ["https://a.example/1"]

    second = run_gather(tmp_path, fetcher=fetcher, extractor=lambda html: "text")
    assert second == first
    assert second["fingerprint"]["value"] == first["fingerprint"]["value"]
    assert calls == ["https://a.example/1"], "fetcher must not run again on a fingerprint match"


def test_gather_regenerates_when_fingerprint_mismatches(tmp_path):
    calls = []

    def fetcher(url):
        calls.append(url)
        return "<html>body</html>"

    run_gather(tmp_path, fetcher=fetcher, extractor=lambda html: "text")
    path = tmp_path / "story-1.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["fingerprint"]["value"] = "stale"
    path.write_text(json.dumps(payload), encoding="utf-8")

    calls.clear()
    run_gather(tmp_path, fetcher=fetcher, extractor=lambda html: "text")
    assert calls == ["https://a.example/1"], "a stale fingerprint must not be reused"
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert rewritten["fingerprint"]["value"] != "stale"


def test_gather_regenerates_when_file_has_no_fingerprint(tmp_path):
    callers = []

    def fetcher(url):
        callers.append(url)
        return "<html>body</html>"

    run_gather(tmp_path, fetcher=fetcher, extractor=lambda html: "text")
    path = tmp_path / "story-1.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["fingerprint"]
    path.write_text(json.dumps(payload), encoding="utf-8")

    callers.clear()
    run_gather(tmp_path, fetcher=fetcher, extractor=lambda html: "text")
    assert callers == ["https://a.example/1"], "a pre-fingerprint file must be re-fetched"


def test_extract_text_uses_trafilatura_on_real_html():
    text = gather.extract_text("<html><head><title>t</title></head><body><article><h1>Hello world</h1><p>This is an article body for extraction.</p></article></body></html>")
    assert text is not None
    assert "Hello world" in text
    assert "article body" in text


def test_trafilatura_settings_keep_all_default_options():
    from trafilatura.downloads import DEFAULT_CONFIG

    settings = gather._trafilatura_settings()
    for option in DEFAULT_CONFIG.defaults():
        assert settings.has_option("DEFAULT", option), option
    assert settings.getint("DEFAULT", "download_timeout") == gather.FETCH_TIMEOUT_SECONDS
    assert settings.get("DEFAULT", "USER_AGENTS") == gather.USER_AGENT


# --- robots.txt --------------------------------------------------------------


class _RobotsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/robots.txt":
            body = b"User-agent: *\nDisallow: /private/\n"
        elif self.path.startswith("/private/"):
            body = b""
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        else:
            body = b"<html><body><h1>public page</h1></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture()
def robots_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RobotsHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield server, base
    server.shutdown()
    thread.join()


def test_robots_allowed_denies_disallowed_path(robots_server):
    server, base = robots_server
    cache = {}
    assert gather.robots_allowed(f"{base}/news/1", cache=cache) is True
    assert gather.robots_allowed(f"{base}/private/secret", cache=cache) is False


def test_robots_allowed_caches_per_host(robots_server):
    server, base = robots_server
    cache = {}
    gather.robots_allowed(f"{base}/news/1", cache=cache)
    gather.robots_allowed(f"{base}/news/2", cache=cache)
    assert len(cache) == 1


def test_robots_allowed_allow_on_unreachable():
    cache = {}
    assert gather.robots_allowed("http://127.0.0.1:1/x", timeout=1, cache=cache) is True


# --- fetch:false, final_url and fetch health ---------------------------------


def test_gather_skips_fetch_disabled_sources(tmp_path):
    calls = []

    def fetcher(url):
        calls.append(url)
        return "<html>x</html>"

    result = run_gather(tmp_path, items=[item(1, fetchable=False)], fetcher=fetcher)
    source = result["sources"][0]
    assert source["status"] == "skipped"
    assert source["error"] == "source fetch disabled"
    assert source["text"] == ""
    assert calls == [], "a fetch-disabled source must never hit the network"


def test_gather_records_final_url_from_tuple_fetcher(tmp_path):
    def fetcher(url):
        return "<html>x</html>", "https://redirect.example/final"

    result = run_gather(
        tmp_path,
        items=[item(1, "https://t.co/x")],
        fetcher=fetcher,
        extractor=lambda html: "text",
    )
    source = result["sources"][0]
    assert source["status"] == "ok"
    assert source["final_url"] == "https://redirect.example/final"


def test_gather_records_final_url_equal_to_link_for_plain_fetcher(tmp_path):
    result = run_gather(tmp_path, fetcher=lambda url: "<html>x</html>", extractor=lambda html: "text")
    assert result["sources"][0]["final_url"] == "https://a.example/1"


def test_redirect_to_another_domain_is_recorded_and_demoted_to_tier3(tmp_path):
    # A short link on a configured tier-1 feed redirects to a blog we do not
    # configure: the page must be credited to the domain it finally lived on.
    def fetcher(url):
        return "<html>page</html>", "https://someblog.example/post"

    result = run_gather(
        tmp_path,
        items=[item(1, "https://t.co/x", "Xbox Wire", 1, "microsoft")],
        fetcher=fetcher,
        extractor=lambda html: "text",
    )
    source = result["sources"][0]
    assert source["final_url"] == "https://someblog.example/post"

    sources = [{"name": "Xbox Wire", "site": "https://news.xbox.com", "tier": 1, "owner": "microsoft"}]
    ingest.reattribute_gathered(result, sources)
    # Post-gather re-attribution uses final_url, so the unconfigured domain wins:
    # the source drops to tier 3 and can no longer confirm a story (PLAN.md
    # principle: tier 3 never counts toward confirmation).
    assert source["source_name"] == "someblog.example"
    assert source["tier"] == 3
    assert source["owner"] == "someblog.example"
    assert source["external"] is True


def test_same_domain_redirect_keeps_the_source_tier(tmp_path):
    # eurogamer.net -> www.eurogamer.net is the same registrable domain, so the
    # configured source keeps its tier.
    def fetcher(url):
        return "<html>page</html>", "https://www.eurogamer.net/foo"

    result = run_gather(
        tmp_path,
        items=[item(1, "https://eurogamer.net/foo", "Eurogamer", 2, "ign-entertainment")],
        fetcher=fetcher,
        extractor=lambda html: "text",
    )
    sources = [{"name": "Eurogamer", "site": "https://www.eurogamer.net", "tier": 2, "owner": "ign-entertainment"}]
    ingest.reattribute_gathered(result, sources)
    source = result["sources"][0]
    assert source["final_url"] == "https://www.eurogamer.net/foo"
    assert source["tier"] == 2
    assert source["source_name"] == "Eurogamer"


class _RedirectHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/short":
            self.send_response(302)
            self.send_header("Location", "/final")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = b"<html><body><h1>final page</h1></body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_fetcher_follows_redirect_and_reports_final_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        html, final_url = gather.fetch_html_and_url(f"{base}/short")
        assert html is not None and "final page" in html
        assert final_url == f"{base}/final"
    finally:
        server.shutdown()
        thread.join()


class _ForbiddenHandler(BaseHTTPRequestHandler):
    requests = 0

    def do_GET(self):
        type(self).requests += 1
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def test_403_is_not_retried():
    _ForbiddenHandler.requests = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ForbiddenHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/blocked"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            gather.fetch_html_and_url(url)
        assert excinfo.value.code == 403
        assert _ForbiddenHandler.requests == 1, "a 403 must not be retried"
    finally:
        server.shutdown()
        thread.join()


def test_non_html_response_is_rejected():
    class _JsonHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"not": "html"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _JsonHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/data.json"
        with pytest.raises(ValueError, match="not HTML"):
            gather.fetch_html_and_url(url)
    finally:
        server.shutdown()
        thread.join()


def test_update_fetch_health_tracks_success_and_failure_per_domain(tmp_path):
    path = tmp_path / "fetch-health.json"
    gathered = {
        "sources": [
            {"link": "https://news.xbox.com/a", "final_url": "https://news.xbox.com/a", "status": "ok", "text": "t"},
            {"link": "https://xbox.com/b", "final_url": "https://xbox.com/b", "status": "fetch-error", "error": "boom"},
            {"link": "https://ign.com/c", "final_url": "https://ign.com/c", "status": "skipped", "error": "source fetch disabled"},
        ]
    }
    data = gather.update_fetch_health(gathered, path, now=NOW)
    assert data["domains"]["xbox.com"]["successes"] == 1
    assert data["domains"]["xbox.com"]["failures"] == 1
    assert data["domains"]["xbox.com"]["last_failure_reason"] == "boom"
    assert "ign.com" not in data["domains"], "a skipped source is not a fetch attempt"
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["updated_at"] == NOW.isoformat()


def test_print_fetch_health_summary_lists_domains():
    data = {"domains": {"xbox.com": {"successes": 1, "failures": 2}}}
    lines = gather.print_fetch_health_summary(data)
    assert lines == ["fetch health: xbox.com 1 ok / 2 failed"]


# --- url_date: the date a dated URL path states -------------------------------


def test_url_date_reads_a_valid_dated_path():
    assert gather.url_date("https://blog.example/2026/10/07/post") == "2026-10-07"
    assert gather.url_date("https://blog.example/2026/10/07") == "2026-10-07"


def test_url_date_rejects_invalid_future_and_absent_dates():
    assert gather.url_date("https://x/2026/13/40/post") is None
    assert gather.url_date("https://x/2026/02/30/post") is None
    assert gather.url_date("https://x/news/post") is None
    assert gather.url_date(None) is None
    assert gather.url_date("https://x/2026/10/07/post", now=NOW) == "2026-10-07"
    # A date after ``now`` is not a publication date.
    assert gather.url_date("https://x/2026/10/20/post", now=NOW) is None


def test_gather_carries_url_date_from_the_final_url_after_redirect(tmp_path):
    def fetcher(url):
        return ("<html>body</html>", "https://blog.example/2026/10/07/canonical")

    payload = run_gather(tmp_path, fetcher=fetcher)
    source = payload["sources"][0]
    assert source["final_url"] == "https://blog.example/2026/10/07/canonical"
    assert source["url_date"] == "2026-10-07"
    # The feed date is left exactly as the item supplied it.
    assert source["published"] is None


def test_gather_url_date_is_null_without_a_dated_path(tmp_path):
    payload = run_gather(tmp_path, fetcher=lambda url: ("<html>body</html>", url))
    assert payload["sources"][0]["url_date"] is None


# --- prose measure: a page is only body when enough of it is prose ------------

NAV_SHELL = "\n".join(
    [
        "Skip to main content",
        "Games",
        "Xbox Game Studios",
        "More",
        "Modern Warfare 4: Campaign Early Access Now Live",
        "By Jane Doe",
        "Keep reading",
        "DMZ Early Access Starts October 20",
        "Modern Warfare 4 Launches October 23 as a Standalone Release",
        "Call of Duty Season 2 Arrives Next Week on All Platforms",
    ]
)

ARTICLE_BODY = "\n".join(
    [
        "The studio confirmed the release date today in a detailed post published on its official blog for fans everywhere.",
        "Players will explore a brand new region when the expansion finally arrives later this calendar year on all platforms.",
        "The update also introduces a cooperative mode that lets up to four friends play the campaign together online together.",
        "A free trial weekend will run before the full launch next month, the studio added at the end of the post.",
    ]
)

PC_GAMER_BODY = "\n".join(
    [
        "Here is everything we know about the new expansion, gathered in one place for you.",
        "- A new region to explore when the update finally arrives later this calendar year.",
        "- A cooperative mode that supports up to four players at once in the campaign.",
        "- A free trial weekend that will run before the full retail launch next month.",
        "- A new progression system with rewards that carry over to the next season.",
        "- A photo mode that lets players pause and frame any moment during play.",
    ]
)


def test_navigation_shell_measures_no_body():
    result = gather.prose_measure(NAV_SHELL)
    assert result["body_status"] == "no_body"
    assert result["prose_chars"] < gather.PROSE_MIN_CHARS
    assert result["prose_lines"] < gather.PROSE_MIN_LINES


def test_four_paragraph_article_body_is_ok():
    result = gather.measure_body(ARTICLE_BODY, gather.DEFAULT_BOILERPLATE_PATTERNS)
    assert result["body_status"] == "ok"
    assert result["prose_lines"] >= gather.PROSE_MIN_LINES
    assert result["prose_chars"] >= gather.PROSE_MIN_CHARS


def test_pc_gamer_style_bullets_and_short_intro_still_measure_ok():
    result = gather.prose_measure(PC_GAMER_BODY)
    assert result["body_status"] == "ok"
    assert result["prose_lines"] >= gather.PROSE_MIN_LINES


def test_boilerplate_lines_are_removed_before_measuring():
    cleaned = gather.strip_boilerplate(NAV_SHELL, gather.DEFAULT_BOILERPLATE_PATTERNS)
    assert "Skip to main content" not in cleaned
    assert "Keep reading" not in cleaned
    assert "Modern Warfare 4: Campaign Early Access Now Live" in cleaned


def test_gather_uses_feed_content_when_the_page_is_no_body(tmp_path):
    result = gather.gather(
        cluster([{**item(1), "content": ARTICLE_BODY}]),
        output_dir=tmp_path,
        fetcher=lambda url: "<html>nav</html>",
        extractor=lambda html: NAV_SHELL,
        robots_call=always_true,
        delay=0,
    )
    source = result["sources"][0]
    assert source["status"] == "ok"
    assert source["body_status"] == "ok"
    assert source["text_origin"] == "feed"
    assert source["text"] == ARTICLE_BODY


def test_source_with_no_page_or_feed_body_becomes_headline_only(tmp_path):
    result = run_gather(
        tmp_path,
        fetcher=lambda url: "<html>x</html>",
        extractor=lambda html: NAV_SHELL,
    )
    source = result["sources"][0]
    assert source["status"] == "ok"
    assert source["body_status"] == "headline_only"
    assert source["text_origin"] == "page"
    assert source["text"] == NAV_SHELL


# --- sentence measure: prose sentences, not lines ----------------------------

TECHPOWERUP_POST = " ".join(
    [
        "Nvidia has officially confirmed the launch window for its next-generation graphics card lineup during a briefing this week.",
        "The company stated that the new cards will arrive in early 2027, roughly a year after the current generation debuted.",
        "According to the briefing, the flagship model will target 4K gaming at high refresh rates with improved ray tracing.",
        "Pricing has not been finalized, though analysts expect the range to start where the previous series did last year.",
        "Board partners are reportedly preparing overclocked variants with beefier coolers for enthusiasts who want headroom.",
        "The new architecture promises better power efficiency, which should translate into quieter cards under sustained loads.",
        "Laptop versions are expected to follow a few months later, bringing the same design to thin and light machines too.",
        "Early benchmarks leaked last month suggested meaningful gains, but Nvidia has not independently verified those figures.",
        "Supplies are expected to be limited at first, following the pattern seen with recent high-demand hardware launches.",
        "Developers we spoke with said the extra memory will help with texture-heavy titles releasing next year across platforms.",
        "A full reveal is scheduled for the company's spring event, where pricing and availability details are expected.",
    ]
)

TWO_LONG_SENTENCES = (
    "Nvidia has officially confirmed the launch window for its next-generation graphics card lineup during a press briefing "
    "held this week, and board partners are already teasing their designs for the new hardware. The company added that "
    "pricing and availability details will be shared much closer to the release date, though early benchmarks leaked last "
    "month suggest solid generational gains across the entire product lineup for gamers."
)

FOUR_SENTENCE_PARAGRAPH = (
    "Nvidia has officially confirmed that the next graphics card family will launch during the first half of the year. "
    "The announcement came during a detailed press briefing where the company laid out its product roadmap for gamers. "
    "Partners are already preparing overclocked designs with larger coolers for the flagship models shipping later. "
    "Pricing and full availability details are expected to arrive much closer to the launch date later this year."
)

BOILERPLATE_FIRST_APPEARED = (
    "The post Nvidia confirmed the launch window for its GPU appeared first on TechPowerUp."
)


def test_single_paragraph_eleven_sentence_post_measures_ok():
    result = gather.prose_measure(TECHPOWERUP_POST)
    assert result["body_status"] == "ok"
    assert result["prose_sentences"] == 11
    assert result["prose_lines"] == 11
    assert result["prose_chars"] >= gather.PROSE_MIN_CHARS
    assert 1200 <= len(TECHPOWERUP_POST) <= 1400


def test_two_long_sentences_are_still_no_body():
    result = gather.prose_measure(TWO_LONG_SENTENCES)
    assert result["prose_sentences"] == 2
    assert result["prose_chars"] >= gather.PROSE_MIN_CHARS
    assert result["body_status"] == "no_body"


def test_four_sentence_paragraph_of_about_450_characters_is_ok():
    result = gather.prose_measure(FOUR_SENTENCE_PARAGRAPH)
    assert result["prose_sentences"] == 4
    assert 400 <= len(FOUR_SENTENCE_PARAGRAPH) <= 500
    assert result["body_status"] == "ok"


def test_boilerplate_first_appeared_line_is_no_body():
    assert len(BOILERPLATE_FIRST_APPEARED) == 86
    result = gather.prose_measure(BOILERPLATE_FIRST_APPEARED)
    assert result["prose_chars"] == 86
    assert result["prose_sentences"] == 1
    assert result["body_status"] == "no_body"


def test_sentence_split_never_breaks_after_common_abbreviations():
    may = (
        "Mr. Smith said the U.S. release is set for May, and Dr. Jones added that "
        "vs. mode returns later this year. The team shared the news today."
    )
    etc = "The patch adds maps, skins, etc. The team shared the news today."
    assert gather.prose_measure(may)["prose_sentences"] == 2
    assert gather.prose_measure(etc)["prose_sentences"] == 1

# --- official-link sources (2026-12-22) ---------------------------------------

OUTLET_PAGE = (
    "<html><body><nav><a href='https://robertsspaceindustries.com/'>RSI</a>"
    "<a href='https://robertsspaceindustries.com/privacy'>Privacy</a></nav><article><p>"
    + ("Cloud Imperium dated Squadron 42 today. " * 20)
    + "Read the <a href='https://robertsspaceindustries.com/comm-link/transmission/squadron-42-release-date'>"
    "official post</a> and the <a href='https://pcgamer.com/other'>other story</a>."
    "<a href='https://unrelated.example/squadron-42'>x</a></p></article></body></html>"
)
OFFICIAL = frozenset({"robertsspaceindustries.com", "xbox.com"})


def test_official_links_keeps_matching_article_links_only():
    links = gather.official_links(
        OUTLET_PAGE, "https://gamingonlinux.com/2026/12/squadron", OFFICIAL,
        "Squadron 42 gets a June 2027 release date",
    )
    assert [link["url"] for link in links] == [
        "https://robertsspaceindustries.com/comm-link/transmission/squadron-42-release-date"
    ]


def test_official_links_needs_a_title_word_and_skips_the_own_domain():
    page = "<a href='https://news.xbox.com/en-us/2026/12/01/holiday-sale/'>sale</a>"
    assert gather.official_links(page, "https://x.example/a", OFFICIAL, "Squadron 42 date") == []
    own = "<a href='https://news.xbox.com/en-us/2026/12/18/halo-film/'>Halo film</a>"
    assert gather.official_links(own, "https://news.xbox.com/en-us/a", OFFICIAL, "Halo film") == []


def test_gather_fetches_official_links_as_extra_sources(tmp_path):
    official_url = "https://robertsspaceindustries.com/comm-link/transmission/squadron-42-release-date"
    fetched = []

    def fetcher(url):
        fetched.append(url)
        return (OUTLET_PAGE, url) if "gamingonlinux" in url else (PAGE, url)

    result = gather.gather(
        {"id": "s42", "title": "Squadron 42 gets a June 2027 release date",
         "items": [item(link="https://gamingonlinux.com/2026/12/squadron", name="GamingOnLinux", tier=2)]},
        output_dir=tmp_path, now=NOW, fetcher=fetcher, extractor=lambda html: html,
        robots_call=always_true, delay=0, official_domains=OFFICIAL,
    )
    assert fetched == ["https://gamingonlinux.com/2026/12/squadron", official_url]
    extra = result["sources"][-1]
    assert extra["link"] == official_url and extra["official_link"] is True
    assert extra["source_domain"] == "gamingonlinux.com" and extra["status"] == "ok"

    # Re-attribution credits the official site at tier 1 ...
    sites = [{"name": "Roberts Space Industries", "site": "https://robertsspaceindustries.com",
              "owner": "cloud imperium games", "tier": 1, "region": "global"}]
    ingest.reattribute_gathered(result, sites)
    assert (extra["source_name"], extra["tier"], extra["owner"]) == (
        "Roberts Space Industries", 1, "cloud imperium games"
    )


def test_an_official_link_on_an_unconfigured_domain_is_tier_3():
    source = {"link": "https://unknown.example/a", "final_url": "https://unknown.example/a",
              "source_name": "GamingOnLinux", "source_domain": "gamingonlinux.com", "tier": None}
    ingest.reattribute_gathered({"sources": [source]}, [])
    assert source["tier"] == 3


def test_gather_without_official_domains_follows_no_links(tmp_path):
    fetched = []

    def fetcher(url):
        fetched.append(url)
        return (OUTLET_PAGE, url)

    gather.gather(
        {"id": "s42b", "title": "Squadron 42 gets a June 2027 release date",
         "items": [item(link="https://gamingonlinux.com/2026/12/squadron", tier=2)]},
        output_dir=tmp_path, now=NOW, fetcher=fetcher, extractor=lambda html: html,
        robots_call=always_true, delay=0,
    )
    assert fetched == ["https://gamingonlinux.com/2026/12/squadron"]


def test_load_official_sites_skips_bad_entries(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "official_sites:\n"
        "  - {name: Roberts Space Industries, site: https://robertsspaceindustries.com, owner: cloud imperium games}\n"
        "  - {name: Broken}\n",
        encoding="utf-8",
    )
    sites = ingest.load_official_sites(path)
    assert [(s["name"], s["tier"]) for s in sites] == [("Roberts Space Industries", 1)]
    assert ingest.official_domains(sites) == frozenset({"robertsspaceindustries.com"})


@pytest.mark.parametrize("html, title", [
    ("<title>Vampire Party on Steam</title>", "Vampire Party"),
    ("<title>Save 20% on Baldur&#39;s Gate 3 on Steam</title>", "Baldur's Gate 3"),
    ("<title>\n Squadron 42 release date </title>", "Squadron 42 release date"),
    ("<p>no title</p>", ""),
])
def test_page_title_is_the_pages_own_name(html, title):
    assert gather.page_title(html) == title


def test_an_official_link_keeps_its_page_title(tmp_path):
    official_url = "https://robertsspaceindustries.com/comm-link/transmission/squadron-42-release-date"

    def fetcher(url):
        return (OUTLET_PAGE, url) if "gamingonlinux" in url else ("<title>Squadron 42</title>" + PAGE, url)

    result = gather.gather(
        {"id": "s42t", "title": "Squadron 42 gets a June 2027 release date",
         "items": [item(link="https://gamingonlinux.com/2026/12/squadron", tier=2)]},
        output_dir=tmp_path, now=NOW, fetcher=fetcher, extractor=lambda html: html,
        robots_call=always_true, delay=0, official_domains=OFFICIAL,
    )
    assert (result["sources"][-1]["link"], result["sources"][-1]["title"]) == (official_url, "Squadron 42")


def test_a_store_chart_page_is_not_followed_as_an_official_source():
    # 2026-12-29: Steam's weekly chart became the "official source" of a Steam Deck sales estimate
    page = '<a href="https://store.steampowered.com/charts/topsellers/US/2026-12-15">Steam Deck sales chart</a>'
    assert gather.official_links(page, "https://kitguru.net/a", {"steampowered.com"}, "Steam Deck sales fall") == []
