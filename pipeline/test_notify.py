import json
import logging
import urllib.error

import pytest

import notify

TOKEN = "123456:SECRET-TOKEN-VALUE"


class FakeResponse:
    def __init__(self, payload=None, status=200, raw=None):
        self.status = status
        self._raw = raw if raw is not None else json.dumps(payload if payload is not None else {"ok": True}).encode()

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def make_opener(response=None, error=None, calls=None):
    def opener(request, timeout=None):
        if calls is not None:
            calls.append((request, timeout))
        if error is not None:
            raise error
        return response or FakeResponse()

    return opener


# --- send_telegram ------------------------------------------------------------


def test_send_posts_the_message_and_reports_success():
    calls = []
    sent = notify.send_telegram(
        "hello <b>there</b>", token=TOKEN, chat_id="42", opener=make_opener(calls=calls), timeout=7
    )
    assert sent is True
    request, timeout = calls[0]
    assert request.full_url.endswith(f"/bot{TOKEN}/sendMessage")
    assert request.get_method() == "POST"
    assert timeout == 7
    body = json.loads(request.data)
    assert body == {
        "chat_id": "42",
        "text": "hello <b>there</b>",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


def test_send_without_credentials_is_skipped_and_never_calls_out(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    calls = []
    assert notify.send_telegram("x", opener=make_opener(calls=calls)) is False
    assert calls == []


def test_send_reads_credentials_from_the_environment(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "99")
    calls = []
    assert notify.send_telegram("x", opener=make_opener(calls=calls)) is True
    assert json.loads(calls[0][0].data)["chat_id"] == "99"


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None),
        urllib.error.URLError("no route"),
        TimeoutError("slow"),
        OSError("boom"),
        ValueError("bad"),
    ],
)
def test_send_never_raises_and_never_logs_the_token(error, caplog):
    caplog.set_level(logging.DEBUG)
    assert notify.send_telegram("x", token=TOKEN, chat_id="1", opener=make_opener(error=error)) is False
    assert "SECRET-TOKEN-VALUE" not in caplog.text
    assert "api.telegram.org" not in caplog.text


@pytest.mark.parametrize(
    "response",
    [
        FakeResponse({"ok": False}),
        FakeResponse({"ok": True}, status=500),
        FakeResponse(raw=b"not json"),
        FakeResponse(raw=b'["a list"]'),
    ],
)
def test_send_is_false_when_telegram_does_not_accept(response, caplog):
    caplog.set_level(logging.DEBUG)
    assert notify.send_telegram("x", token=TOKEN, chat_id="1", opener=make_opener(response=response)) is False
    assert "SECRET-TOKEN-VALUE" not in caplog.text


def test_long_messages_are_cut_on_a_line_boundary():
    line = "<b>row</b> " + "x" * 90
    text = "\n".join([line] * 80)
    sent_text = []

    def opener(request, timeout=None):
        sent_text.append(json.loads(request.data)["text"])
        return FakeResponse()

    assert notify.send_telegram(text, token=TOKEN, chat_id="1", opener=opener)
    assert len(sent_text[0]) <= notify.MAX_MESSAGE_CHARS
    assert all(row == line for row in sent_text[0].split("\n"))


# --- article_title ------------------------------------------------------------


def test_article_title_reads_the_front_matter(tmp_path):
    path = tmp_path / "a.md"
    path.write_text('---\ntitle: "Sony shows a PS5 collection"\ndescription: d\n---\n\nbody\n', encoding="utf-8")
    assert notify.article_title(path) == "Sony shows a PS5 collection"


def test_article_title_ignores_a_title_line_in_the_body(tmp_path):
    path = tmp_path / "a.md"
    path.write_text("---\ndescription: d\n---\n\ntitle: not the title\n", encoding="utf-8")
    assert notify.article_title(path) is None


def test_article_title_of_a_missing_file_is_none(tmp_path):
    assert notify.article_title(tmp_path / "missing.md") is None
    assert notify.article_title(None) is None


# --- build_message ------------------------------------------------------------

PR = "https://github.com/aman4ds1/gamersxpress/pull/7"
RUN = "https://github.com/aman4ds1/gamersxpress/actions/runs/55"


def test_completed_run_announces_the_draft_with_the_pull_request_link():
    message = notify.build_message(
        {"status": "completed", "slug": "a-slug", "category": "hardware"},
        title="NVIDIA <launches> a card",
        pr_url=PR,
        run_url=RUN,
    )
    assert "Draft ready" in message
    assert "NVIDIA &lt;launches&gt; a card" in message
    assert f'<a href="{PR}">Review the pull request</a>' in message
    assert "hardware" in message


def test_a_relayed_report_is_flagged():
    message = notify.build_message(
        {"status": "completed", "slug": "s", "verification": "single-origin"}, pr_url=PR
    )
    assert "Relayed report" in message


def test_completed_run_without_a_pull_request_says_so():
    message = notify.build_message({"status": "completed", "slug": "s"}, run_url=RUN)
    assert "No pull request was opened" in message
    assert RUN in message


@pytest.mark.parametrize("url", ["javascript:alert(1)", "http://evil.example/x", "https://github.com.evil.example/x"])
def test_links_that_do_not_point_at_github_are_dropped(url):
    message = notify.build_message({"status": "completed", "slug": "s"}, pr_url=url, run_url=url)
    assert "href" not in message


def test_failed_run_lists_the_first_failures_and_counts_the_rest():
    report = {
        "status": "failed",
        "slug": "draft-slug",
        "error": "publish gates failed",
        "failures": ["f1", "f2", "f3", "f4", "f5"],
    }
    message = notify.build_message(report, run_url=RUN)
    assert "Draft failed its checks" in message
    assert "• f1" in message and "• f3" in message
    assert "f4" not in message
    assert "and 2 more" in message
    assert RUN in message


def test_failed_run_without_a_slug_is_a_run_failure():
    message = notify.build_message({"status": "failed", "error": "boom"})
    assert "Pipeline run failed" in message
    assert "boom" in message


def test_an_open_breaker_is_announced_on_the_failing_run():
    message = notify.build_message({"status": "failed", "slug": "s", "breaker": {"open": True}})
    assert "Circuit breaker is open" in message


@pytest.mark.parametrize("status", ["nothing", "skipped", "paused"])
def test_quiet_runs_send_nothing(status):
    assert notify.build_message({"status": status}) is None


def test_a_paused_run_with_an_open_breaker_does_not_repeat_the_alert():
    assert notify.build_message({"status": "paused", "breaker": {"open": True}}) is None


def test_a_failed_run_shows_how_close_the_breaker_is():
    message = notify.build_message(
        {"status": "failed", "slug": "s", "breaker": {"consecutive_failures": 3, "open": False}, "breaker_threshold": 5}
    )
    assert "Faults in a row: 3/5" in message
    assert "Circuit breaker is open" not in message


def test_a_rejected_story_says_it_is_not_a_fault_and_counts_against_its_own_limit():
    message = notify.build_message({
        "status": "failed", "slug": "s", "failure_kind": "rejection",
        "breaker": {"consecutive_failures": 0, "consecutive_rejections": 4, "open": False},
        "breaker_threshold": 5, "rejection_threshold": 10,
    })
    assert "not a pipeline fault" in message
    assert "Rejections in a row: 4/10" in message and "Faults in a row" not in message


def test_a_failed_run_without_a_threshold_shows_no_count():
    assert "Failures in a row" not in notify.build_message(
        {"status": "failed", "slug": "s", "breaker": {"consecutive_failures": 3}}
    )


def test_a_paused_run_due_a_reminder_says_publishing_is_still_paused():
    message = notify.build_message(
        {"status": "paused", "breaker_reminder": True, "breaker": {"open": True, "recent_failures": ["a", "last one"]}},
        run_url=RUN,
    )
    assert "still paused" in message
    assert "last one" in message
    assert RUN in message


def test_a_reminder_flag_alone_never_alerts_without_an_open_breaker():
    assert notify.build_message({"status": "paused", "breaker_reminder": True, "breaker": {"open": False}}) is None


def test_the_reset_message_says_publishing_resumed():
    message = notify.build_breaker_reset_message(RUN)
    assert "Publishing resumed" in message and RUN in message


# --- the "published" message (auto mode) ----------------------------------------------------

LIVE = [{"slug": "phantom-blade-zero-sells-4-million", "title": "Phantom Blade Zero sells 4 million copies",
         "description": "S-Game says the action RPG passed 4 million sales in 72 hours."}]
UNPUBLISH = "https://github.com/aman4ds1/gamersxpress/actions/workflows/unpublish.yml"


def test_the_live_message_has_the_title_the_summary_the_live_link_and_the_takedown():
    message = notify.build_live_message(LIVE, unpublish_url=UNPUBLISH)
    assert message.startswith("✅ <b>Published:</b> Phantom Blade Zero sells 4 million copies")
    assert "S-Game says the action RPG passed 4 million sales in 72 hours." in message
    assert '<a href="https://gamersxpress.com/news/phantom-blade-zero-sells-4-million/">Read it live</a>' in message
    assert f'<a href="{UNPUBLISH}">Unpublish it</a>' in message
    assert "<code>phantom-blade-zero-sells-4-million</code>" in message


def test_the_live_message_without_a_takedown_link_or_description_is_still_complete():
    message = notify.build_live_message([{"slug": "a-post", "title": "A post"}])
    assert "A post" in message and "Read it live" in message
    assert "Unpublish" not in message and "Wrong?" not in message


def test_the_live_message_lists_every_new_article():
    articles = [{"slug": "one", "title": "One"}, {"slug": "two", "title": "Two"}]
    message = notify.build_live_message(articles)
    assert message.count("Published:") == 2 and "/news/one/" in message and "/news/two/" in message


@pytest.mark.parametrize("articles", [[], [{"title": "No slug"}], [{"slug": ""}]])
def test_there_is_no_live_message_without_an_article(articles):
    assert notify.build_live_message(articles) is None


def test_model_text_in_the_live_message_is_escaped():
    message = notify.build_live_message([{"slug": "a", "title": "<b>Hack</b> & <script>", "description": "x <i>y</i>"}])
    assert "<script>" not in message and "&lt;script&gt;" in message and "&amp;" in message
    assert "<i>y</i>" not in message


def test_the_takedown_link_must_point_at_github():
    message = notify.build_live_message(LIVE, unpublish_url="https://evil.example/unpublish")
    assert "evil.example" not in message and "Unpublish it" not in message


def test_the_live_link_always_points_at_the_site_whatever_the_slug_says(monkeypatch):
    monkeypatch.setenv("SITE_URL", "https://staging.example/")
    message = notify.build_live_message([{"slug": "a-post", "title": "A post"}])
    assert 'href="https://staging.example/news/a-post/"' in message
    assert notify.article_url("a-post") == "https://staging.example/news/a-post/"


def test_the_site_link_helper_refuses_other_hosts():
    assert notify._link("https://evil.example/x", "x", prefix=notify.site_url()) is None
    assert notify._link("https://gamersxpress.com/x", "x", prefix=notify.site_url())


def test_a_run_that_already_published_sends_no_draft_alert():
    report = {"status": "completed", "slug": "a-post", "category": "pc", "mode": "auto"}
    assert notify.build_message(report, title="A post", published=True) is None
    assert "Draft ready" in notify.build_message(report, title="A post")


def test_a_failed_run_is_still_reported_when_the_published_flag_is_set():
    report = {"status": "failed", "slug": "a-post", "failures": ["x"]}
    assert "Draft failed its checks" in notify.build_message(report, published=True)


def test_the_deploy_failed_message_links_the_run_and_only_github_links():
    message = notify.build_deploy_failed_message("https://github.com/o/r/actions/runs/5")
    assert "Deploy failed" in message and 'href="https://github.com/o/r/actions/runs/5"' in message
    assert "href" not in notify.build_deploy_failed_message("https://evil.example/run")
    assert "Deploy failed" in notify.build_deploy_failed_message(None)


def test_the_unpublished_message_names_the_article():
    message = notify.build_unpublished_message("a-post", "A post", "https://github.com/o/r/actions/runs/6")
    assert "Unpublished:</b> A post" in message and "runs/6" in message
    assert "Unpublished:</b> a-post" in notify.build_unpublished_message("a-post")


def test_article_description_reads_the_front_matter(tmp_path):
    path = tmp_path / "a.md"
    path.write_text('---\ntitle: "T"\ndescription: "One line."\n---\n\ndescription: not this one\n', encoding="utf-8")
    assert notify.article_description(path) == "One line."
    # A "description:" line in the body is not the article's description.
    path.write_text("---\ntitle: T\n---\n\ndescription: in the body\n", encoding="utf-8")
    assert notify.article_description(path) is None
    assert notify.article_description(tmp_path / "missing.md") is None
    assert notify.article_description(None) is None



def test_verifier_skip_is_reported_as_a_technical_failure_not_a_rejection():
    report = {
        "status": "skipped", "skip_role": "verifier", "slug": "nioh-3-xbox",
        "story_title": "Nioh 3 Is Coming to Xbox in 2027",
        "error": "all providers failed for role 'verifier': truncated response (finish_reason=length)",
        "breaker": {"consecutive_failures": 2, "open": False},
    }
    text = notify.build_message(report, run_url="https://github.com/o/r/actions/runs/9")
    assert "Verification could not complete" in text
    assert "Nioh 3 Is Coming to Xbox in 2027" in text
    assert "not a rejection" in text and "breaker was not counted" in text
    assert "finish_reason=length" in text
    assert "actions/runs/9" in text
    assert "Draft failed its checks" not in text


def test_other_skipped_runs_stay_quiet():
    assert notify.build_message({"status": "skipped", "skip_role": "writer", "error": "HTTP 503"}) is None
    assert notify.build_message({"status": "skipped", "error": "HTTP 503"}) is None


# --- the Telegram "Reset breaker" button --------------------------------------


def test_send_attaches_buttons_only_when_given():
    calls = []
    notify.send_telegram("x", token=TOKEN, chat_id="1", opener=make_opener(calls=calls), reply_markup=notify.RESET_BUTTON)
    body = json.loads(calls[0][0].data)
    assert body["reply_markup"] == {"inline_keyboard": [[{"text": "Reset breaker", "callback_data": "reset_breaker"}]]}
    calls.clear()
    notify.send_telegram("x", token=TOKEN, chat_id="1", opener=make_opener(calls=calls))
    assert "reply_markup" not in json.loads(calls[0][0].data)


def test_the_reset_button_rides_on_every_alert_that_says_the_breaker_is_open():
    assert notify.reset_button_for({"status": "failed", "breaker": {"open": True}}) == notify.RESET_BUTTON
    assert notify.reset_button_for(
        {"status": "paused", "breaker_reminder": True, "breaker": {"open": True}}
    ) == notify.RESET_BUTTON
    # No button while the breaker is closed, or on a paused run that sends no alert.
    assert notify.reset_button_for({"status": "failed", "breaker": {"open": False, "consecutive_failures": 4}}) is None
    assert notify.reset_button_for({"status": "paused", "breaker": {"open": True}}) is None
    assert notify.reset_button_for({"status": "completed", "breaker": {}}) is None


def test_the_button_value_matches_the_telegram_worker():
    import pathlib
    worker = (pathlib.Path(__file__).resolve().parents[1] / "workers/telegram-topic/index.mjs").read_text(encoding="utf-8")
    assert f"RESET_CALLBACK = '{notify.RESET_BUTTON['inline_keyboard'][0][0]['callback_data']}'" in worker


# --- the cover photo and the social drafts (docs/PLAN.md stage 13) -------------------


def test_send_photo_uploads_the_cover_with_an_html_caption(tmp_path):
    cover = tmp_path / "c.webp"
    cover.write_bytes(b"RIFFcover")
    calls = []
    assert notify.send_photo(cover, "<b>Published</b>", token=TOKEN, chat_id="42", opener=make_opener(calls=calls))
    [(request, _)] = calls
    assert request.full_url.endswith("/sendPhoto")
    assert request.headers["Content-type"].startswith("multipart/form-data; boundary=")
    body = request.data
    assert b'name="chat_id"\r\n\r\n42\r\n' in body and b'name="parse_mode"\r\n\r\nHTML\r\n' in body
    assert b"<b>Published</b>" in body and b"Content-Type: image/webp\r\n\r\nRIFFcover\r\n" in body


def test_send_photo_reports_failure_without_logging_the_token(tmp_path, caplog):
    cover = tmp_path / "c.webp"
    cover.write_bytes(b"RIFFcover")
    error = urllib.error.HTTPError(f"https://api.telegram.org/bot{TOKEN}/sendPhoto", 400, "Bad", {}, None)
    with caplog.at_level(logging.INFO):
        assert not notify.send_photo(cover, "c", token=TOKEN, chat_id="42", opener=make_opener(error=error))
    assert TOKEN not in caplog.text and "HTTP 400" in caplog.text


def test_send_photo_skips_a_missing_cover_and_missing_credentials(tmp_path):
    calls = []
    assert not notify.send_photo(tmp_path / "none.webp", "c", token=TOKEN, chat_id="42", opener=make_opener(calls=calls))
    assert not notify.send_photo(tmp_path / "none.webp", "c", token="", chat_id="", opener=make_opener(calls=calls))
    assert calls == []


def test_a_long_caption_is_cut_on_a_line_boundary(tmp_path):
    cover = tmp_path / "c.webp"
    cover.write_bytes(b"RIFF")
    calls = []
    caption = "\n".join(["<b>line</b>"] * 200)
    notify.send_photo(cover, caption, token=TOKEN, chat_id="42", opener=make_opener(calls=calls))
    sent = calls[0][0].data.split(b'name="caption"\r\n\r\n', 1)[1].split(b"\r\n--", 1)[0].decode()
    assert len(sent) <= notify.MAX_CAPTION_CHARS and sent.endswith("<b>line</b>")


SOCIAL_URL = "https://gamersxpress.com/news/new-post/"
SOCIAL = {
    "url": SOCIAL_URL,
    "x_post": "Studio <X> announced a sequel & more.",
    "x_reply": f"What the studio said:\n{SOCIAL_URL}",
    "reddit_title": "Studio announces sequel",
    "reddit_body": f"- One\n- Two\n- Three\n\nFull story: {SOCIAL_URL}",
}


def test_the_social_message_has_three_copyable_blocks_escaped():
    message = notify.build_social_message({"slug": "new-post", "title": "New post", "social": SOCIAL})
    assert message.count("<pre>") == 4
    assert "<pre>Studio &lt;X&gt; announced a sequel &amp; more.</pre>" in message
    assert f"<pre>What the studio said:\n{SOCIAL_URL}</pre>" in message
    assert "X post" in message and "X first reply" in message and "Reddit" in message


def test_social_drafts_that_point_anywhere_else_are_not_sent():
    elsewhere = {**SOCIAL, "x_reply": "Read: https://evil.example/"}
    assert notify.build_social_message({"slug": "new-post", "social": elsewhere}) is None
    assert notify.build_social_message({"slug": "other-post", "social": SOCIAL}) is None
    assert notify.build_social_message({"slug": "new-post", "social": None}) is None


def test_announce_sends_the_photo_then_the_drafts(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(notify, "send_photo", lambda path, caption, **kw: events.append(("photo", caption)) or True)
    monkeypatch.setattr(notify, "send_telegram", lambda text, **kw: events.append(("text", text)) or True)
    notify.announce_article({"slug": "new-post", "title": "New post", "cover": "c.webp", "social": SOCIAL})
    assert [kind for kind, _ in events] == ["photo", "text"]
    assert "Published" in events[0][1] and "<pre>" in events[1][1]


def test_announce_falls_back_to_text_when_the_photo_is_refused_or_missing(monkeypatch):
    events = []
    monkeypatch.setattr(notify, "send_photo", lambda path, caption, **kw: events.append("photo") or False)
    monkeypatch.setattr(notify, "send_telegram", lambda text, **kw: events.append(text) or True)
    notify.announce_article({"slug": "new-post", "title": "New post", "cover": "c.webp", "social": None})
    notify.announce_article({"slug": "new-post", "title": "New post", "cover": None, "social": None})
    assert events[0] == "photo" and "Published" in events[1] and "No social drafts" in events[1]
    assert len(events) == 3 and "Published" in events[2]
