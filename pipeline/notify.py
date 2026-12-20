"""Telegram alerts for the scheduled pipeline (docs/CI-SETUP.md).

The workflow calls :func:`build_message` and :func:`send_telegram` after every
run. One short message at most: a draft is ready, a draft failed its checks, a
run failed, or the circuit breaker opened. Quiet runs (nothing to cover, paused,
skipped) send nothing, except a run skipped because no verifier returned a usable
verdict: that is reported as a technical failure, never as a rejected story. In auto mode a published article is announced once the
site is live (:func:`build_live_message`, sent by the Announce workflow after a
successful deploy), not when the pipeline run ends.

An alert must never break a run, so :func:`send_telegram` never raises. The bot
token sits inside the request URL, so nothing here logs a URL, a request or a
response body: only a status code or an exception class name.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("gamersxpress.pipeline.notify")

TELEGRAM_API = "https://api.telegram.org"
#: Telegram allows 4096 characters; stay well under it.
MAX_MESSAGE_CHARS = 3500
#: Links in a message must point at GitHub, whatever the caller passes in.
GITHUB_URL_PREFIX = "https://github.com/"
#: The live site; an article link in a message must point here (override with SITE_URL).
SITE_URL = "https://gamersxpress.com"


def _clip(text: str) -> str:
    """Cut a message to the limit on a line boundary, so no HTML tag is split."""
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    head = text[:MAX_MESSAGE_CHARS]
    return head.rsplit("\n", 1)[0] if "\n" in head else head


def send_telegram(
    text: str,
    *,
    token: str | None = None,
    chat_id: str | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 15.0,
    api_base: str = TELEGRAM_API,
    reply_markup: dict | None = None,
) -> bool:
    """Send ``text`` (Telegram HTML) to the configured chat. Never raises.

    Returns True only when Telegram accepted the message. Missing credentials
    are not an error: the alert is skipped.
    """
    token = (token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = str(chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not chat:
        logger.info("telegram is not configured: alert skipped")
        return False
    payload_out: dict[str, Any] = {
        "chat_id": chat,
        "text": _clip(text),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload_out["reply_markup"] = reply_markup
    body = json.dumps(payload_out).encode("utf-8")
    request = urllib.request.Request(
        f"{api_base}/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        logger.warning("telegram alert failed: HTTP %s", exc.code)
        return False
    except (OSError, ValueError, TimeoutError) as exc:
        # URLError is an OSError; the class name is enough, never the message.
        logger.warning("telegram alert failed: %s", type(exc).__name__)
        return False
    accepted = status == 200 and isinstance(payload, dict) and bool(payload.get("ok"))
    if not accepted:
        logger.warning("telegram alert was not accepted (status %s)", status)
    return accepted


def _escape(value: Any, limit: int = 200) -> str:
    """One line of plain text, shortened and escaped for Telegram HTML."""
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return html.escape(text, quote=False)


def _link(url: str | None, label: str, prefix: str = GITHUB_URL_PREFIX) -> str | None:
    """An HTML link, only when the URL starts with ``prefix`` (GitHub by default)."""
    if not url or not str(url).startswith(prefix):
        return None
    return f'<a href="{html.escape(str(url), quote=True)}">{_escape(label, 80)}</a>'


def site_url() -> str:
    """The live site's address without a trailing slash."""
    return (os.environ.get("SITE_URL") or SITE_URL).strip().rstrip("/")


def article_url(slug: str) -> str:
    """The public address of an article (``/news/<slug>/``)."""
    return f"{site_url()}/news/{slug}/"


_TITLE_RE = re.compile(r"^title:\s*(.+?)\s*$", re.MULTILINE)


_DESCRIPTION_RE = re.compile(r"^description:\s*(.+?)\s*$", re.MULTILINE)


def article_description(article_path: str | Path | None) -> str | None:
    """The ``description`` from an article's front matter, if the file is readable."""
    if not article_path:
        return None
    try:
        text = Path(article_path).read_text(encoding="utf-8")
    except OSError:
        return None
    front = text.split("\n---", 2)[0] if text.startswith("---") else ""
    match = _DESCRIPTION_RE.search(front)
    if not match:
        return None
    return match.group(1).strip().strip("\"'") or None


def article_title(article_path: str | Path | None) -> str | None:
    """The ``title`` from an article's front matter, if the file is readable."""
    if not article_path:
        return None
    try:
        text = Path(article_path).read_text(encoding="utf-8")
    except OSError:
        return None
    front = text.split("\n---", 2)[0] if text.startswith("---") else ""
    match = _TITLE_RE.search(front)
    if not match:
        return None
    return match.group(1).strip().strip("\"'") or None


def build_message(
    report: dict,
    *,
    title: str | None = None,
    run_url: str | None = None,
    pr_url: str | None = None,
    published: bool = False,
) -> str | None:
    """The alert for one run, or None when the run needs no alert.

    ``published`` is true when the run already pushed its article to ``main``
    (auto mode): there is no draft to review, and the Announce workflow sends
    the "published" message once the site is live, so this run says nothing.
    """
    status = str(report.get("status") or "")
    breaker = report.get("breaker") if isinstance(report.get("breaker"), dict) else {}
    lines: list[str] = []

    if status == "completed" and published:
        return None
    if status == "completed":
        label = title or report.get("slug") or "new article"
        lines.append(f"📝 <b>Draft ready:</b> {_escape(label)}")
        if report.get("category"):
            lines.append(f"Category: {_escape(report['category'], 40)}")
        if report.get("verification") == "single-origin":
            lines.append("⚠️ Relayed report: one named source, several outlets. Read it harder.")
        review = _link(pr_url, "Review the pull request")
        lines.append(review or "No pull request was opened; see the workflow run.")
        run_link = _link(run_url, "Workflow run")
        if run_link and not review:
            lines.append(run_link)
    elif status == "failed":
        slug = report.get("slug")
        if slug:
            lines.append(f"❌ <b>Draft failed its checks:</b> {_escape(slug, 90)}")
        else:
            lines.append("❌ <b>Pipeline run failed</b>")
        if report.get("error"):
            lines.append(_escape(report["error"], 160))
        failures = report.get("failures")
        if isinstance(failures, list):
            for failure in failures[:3]:
                lines.append(f"• {_escape(failure, 160)}")
            if len(failures) > 3:
                lines.append(f"… and {len(failures) - 3} more")
        run_link = _link(run_url, "Workflow run (draft attached)")
        if run_link:
            lines.append(run_link)
        if report.get("failure_kind") == "rejection":
            counted, limit = breaker.get("consecutive_rejections"), report.get("rejection_threshold")
            lines.append("Story rejected by the checks; this is not a pipeline fault.")
            label = "Rejections in a row"
        else:
            counted, limit = breaker.get("consecutive_failures"), report.get("breaker_threshold")
            label = "Faults in a row"
        if isinstance(counted, int) and counted > 0 and isinstance(limit, int) and limit > 0:
            lines.append(f"{label}: {counted}/{limit}")
        if breaker.get("open"):
            lines.append("🛑 <b>Circuit breaker is open.</b> Runs stay paused until it is reset.")
    elif status == "paused" and report.get("breaker_reminder") and breaker.get("open"):
        # Paused runs are quiet except for one reminder a day, so a missed opening alert cannot hide a pause.
        lines.append("⚠️ <b>Publishing is still paused:</b> the circuit breaker is open.")
        recent = breaker.get("recent_failures")
        if isinstance(recent, list) and recent:
            lines.append(f"Last failure: {_escape(recent[-1], 160)}")
        run_link = _link(run_url, "Workflow run")
        if run_link:
            lines.append(run_link)
        lines.append("Tap Reset breaker below, or run the Pipeline workflow with reset_breaker ticked.")
    elif status == "skipped" and report.get("skip_role") == "verifier":
        # Not a rejection: no verifier returned a usable verdict, so the article was never judged.
        label = report.get("story_title") or report.get("slug") or "the selected story"
        lines.append(f"⚠️ <b>Verification could not complete:</b> {_escape(label, 120)}")
        lines.append(
            "Technical failure, not a rejection: no verifier returned a usable verdict. "
            "The story was skipped unpublished and the circuit breaker was not counted."
        )
        if report.get("error"):
            lines.append(f"Reason: {_escape(report['error'], 200)}")
        run_link = _link(run_url, "Workflow run")
        if run_link:
            lines.append(run_link)
    elif report.get("manual_topic") and status in ("nothing", "skipped", "paused"):
        # A topic the owner asked for must never end in silence.
        lines.append(f"ℹ️ <b>No article for your topic:</b> {_escape(report['manual_topic'], 120)}")
        if report.get("error"):
            lines.append(_escape(report["error"], 160))
        lines.append("Send URLs with the topic, or check the workflow run.")
        run_link = _link(run_url, "Workflow run")
        if run_link:
            lines.append(run_link)
    else:
        return None
    return "\n".join(lines)


#: The "Reset breaker" button. workers/telegram-topic/ handles the tap (same callback_data) by starting the
#: Pipeline workflow with reset_breaker ticked; without that Worker the button does nothing.
RESET_BUTTON = {"inline_keyboard": [[{"text": "Reset breaker", "callback_data": "reset_breaker"}]]}


def reset_button_for(report: dict) -> dict | None:
    """The reset button when this run's alert says the breaker is open, else None."""
    breaker = report.get("breaker") if isinstance(report.get("breaker"), dict) else {}
    if not breaker.get("open"):
        return None
    status = report.get("status")
    if status == "failed" or (status == "paused" and report.get("breaker_reminder")):
        return RESET_BUTTON
    return None


def build_breaker_reset_message(run_url: str | None = None) -> str:
    """The alert sent when the circuit breaker is closed again."""
    lines = ["✅ <b>Publishing resumed:</b> the circuit breaker was reset."]
    run_link = _link(run_url, "Workflow run")
    if run_link:
        lines.append(run_link)
    return "\n".join(lines)


def build_live_message(articles: list[dict], *, unpublish_url: str | None = None) -> str | None:
    """The "published" message for the articles a deploy just made live.

    ``articles`` holds ``{"slug", "title", "description"}`` dicts. Returns None
    when there is nothing new. Each article gets its live link and the way to
    take it down; the message is the owner's check of the final post.
    """
    blocks: list[str] = []
    for article in articles:
        slug = str(article.get("slug") or "")
        if not slug:
            continue
        lines = [f"✅ <b>Published:</b> {_escape(article.get('title') or slug, 140)}"]
        if article.get("description"):
            lines.append(_escape(article["description"], 220))
        live = _link(article_url(slug), "Read it live", prefix=site_url())
        if live:
            lines.append(live)
        takedown = _link(unpublish_url, "Unpublish it", prefix=GITHUB_URL_PREFIX)
        if takedown:
            lines.append(f"Wrong? {takedown}: run it with the slug <code>{_escape(slug, 100)}</code>")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks) if blocks else None


#: Telegram allows 1024 characters in a photo caption.
MAX_CAPTION_CHARS = 1000
#: Most a cover upload may be (Telegram's own photo limit is 10 MB).
MAX_PHOTO_BYTES = 9_000_000


def send_photo(
    photo_path: str | Path,
    caption: str,
    *,
    token: str | None = None,
    chat_id: str | None = None,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 30.0,
    api_base: str = TELEGRAM_API,
) -> bool:
    """Upload ``photo_path`` with an HTML ``caption`` (sendPhoto). Never raises.

    Returns True only when Telegram accepted it, so the caller can fall back to a
    text message. Logs only a status code or an exception class name, like
    :func:`send_telegram`.
    """
    token = (token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    chat = str(chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
    if not token or not chat:
        logger.info("telegram is not configured: photo skipped")
        return False
    try:
        data = Path(photo_path).read_bytes()
    except OSError as exc:
        logger.warning("cover could not be read: %s", type(exc).__name__)
        return False
    if not data or len(data) > MAX_PHOTO_BYTES:
        logger.warning("cover is empty or too large for Telegram (%d bytes)", len(data))
        return False
    if len(caption) > MAX_CAPTION_CHARS:
        head = caption[:MAX_CAPTION_CHARS]
        caption = head.rsplit("\n", 1)[0] if "\n" in head else head
    boundary = f"gx{os.urandom(12).hex()}"
    suffix = Path(photo_path).suffix.lower()
    mime = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg"}.get(suffix, "application/octet-stream")
    parts: list[bytes] = []
    for name, value in (("chat_id", chat), ("caption", caption), ("parse_mode", "HTML")):
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; filename="cover{suffix}"\r\n'
        f"Content-Type: {mime}\r\n\r\n".encode("utf-8") + data + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    request = urllib.request.Request(
        f"{api_base}/bot{token}/sendPhoto",
        data=b"".join(parts),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        logger.warning("telegram photo failed: HTTP %s", exc.code)
        return False
    except (OSError, ValueError, TimeoutError) as exc:
        logger.warning("telegram photo failed: %s", type(exc).__name__)
        return False
    accepted = status == 200 and isinstance(payload, dict) and bool(payload.get("ok"))
    if not accepted:
        logger.warning("telegram photo was not accepted (status %s)", status)
    return accepted


def _copy_block(text: str) -> str:
    """A tap-to-copy block: the text exactly, line breaks kept, escaped for Telegram HTML."""
    return f"<pre>{html.escape(str(text or '').strip(), quote=False)}</pre>"


def build_social_message(article: dict) -> str | None:
    """The ready-to-copy X and Reddit drafts (docs/PLAN.md stage 13), or None without drafts.

    Only the URL the pipeline built for this article's slug is allowed in a draft;
    a record pointing anywhere else is not sent.
    """
    social = article.get("social")
    slug = str(article.get("slug") or "")
    if not isinstance(social, dict) or not slug:
        return None
    url = article_url(slug)
    if social.get("url") != url or url not in str(social.get("x_reply")) or url not in str(social.get("reddit_body")):
        logger.warning("social drafts for %s do not carry the article's own URL: not sent", slug)
        return None
    lines = [
        f"📣 <b>Social drafts:</b> {_escape(article.get('title') or slug, 140)}",
        "",
        "<b>1. X post</b> (attach the cover above, no link)",
        _copy_block(social["x_post"]),
        "<b>2. X first reply</b> (reply to your own post)",
        _copy_block(social["x_reply"]),
        "<b>3. Reddit</b>: title, then text",
        _copy_block(social["reddit_title"]),
        _copy_block(social["reddit_body"]),
    ]
    return "\n".join(lines)


def announce_article(article: dict, *, unpublish_url: str | None = None) -> None:
    """Tell the owner an article is live: cover photo with the live message, then the social drafts.

    Without a cover, or when Telegram refuses the photo, the live message goes as text.
    Never raises.
    """
    message = build_live_message([article], unpublish_url=unpublish_url)
    if not message:
        return
    social_message = build_social_message(article)
    if not social_message:
        message += "\nNo social drafts for this article."
    cover = article.get("cover")
    if not (cover and send_photo(cover, message)):
        send_telegram(message)
    if social_message:
        send_telegram(social_message)


def build_deploy_failed_message(run_url: str | None = None) -> str:
    """The alert for a failed deploy (a published article may not be live)."""
    lines = ["❌ <b>Deploy failed.</b> The site was not updated; a newly published article may not be live."]
    link = _link(run_url, "Deploy run")
    if link:
        lines.append(link)
    return "\n".join(lines)


def build_unpublished_message(slug: str, title: str | None = None, run_url: str | None = None) -> str:
    """The confirmation that an article was taken down."""
    lines = [f"🗑 <b>Unpublished:</b> {_escape(title or slug, 140)}", "The site redeploys without it."]
    link = _link(run_url, "Workflow run")
    if link:
        lines.append(link)
    return "\n".join(lines)
