"""Social post drafts for a published article (docs/PLAN.md stage 13).

After a publish, one ``writer``-role call reads the published article (never the
sources) and drafts an X post, the text of its first reply and three Reddit
bullets. :func:`validate` refuses drafts that break a length limit, carry a link,
mention or emoji, use clickbait, or state a number, quotation, proper name or
month the article does not contain. Code, never the model, adds the article's
live URL. Nothing here posts anywhere: the Announce workflow sends the saved
drafts to the owner's Telegram, and the owner posts them by hand.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("gamersxpress.pipeline.social")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPT_PATH = PROJECT_ROOT / "prompts" / "social.md"
ARTICLE_TOKEN = "{{article}}"

#: X counts 280 characters; the post has no link, emoji or wide characters, so 260 leaves room.
MAX_X_POST = 260
#: The reply is this text, a line break and the link (which X counts as 23 characters).
MAX_X_REPLY_TEXT = 200
MIN_BULLET, MAX_BULLET = 40, 220
BULLET_COUNT = 3
MAX_HASHTAGS = 2

SCHEMA: dict = {
    "type": "object",
    "properties": {
        "x_post": {"type": "string"},
        "x_reply": {"type": "string"},
        "reddit_bullets": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["x_post", "x_reply", "reddit_bullets"],
    "additionalProperties": False,
}

CLICKBAIT = (
    "breaking", "shocking", "insane", "huge", "massive", "finally", "you won't believe",
    "you will never guess", "you'll never guess", "game-changer", "game changer", "must-see", "must see",
    "jaw-dropping", "mind-blowing", "this changes everything",
)
#: Words that claim certainty: allowed only when the article itself uses them.
CERTAINTY_WORDS = ("confirmed", "confirms", "confirm", "official", "officially")
MONTHS = (
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december",
)

_LINK_RE = re.compile(r"https?://|www\.|\b[a-z0-9-]+\.(?:com|net|org|gg|io|co|tv|in|uk)\b", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?<![\w])@\w")
_HASHTAG_RE = re.compile(r"(?<![\w&])#(\w+)")
_NUMBER_RE = re.compile(r"\d[\d,.]*\d|\d")
_QUOTE_RE = re.compile(r"[\"\u201c]([^\"\u201c\u201d]{3,})[\"\u201d]")
#: A word starts at a word boundary, so "2D" or "PS5" is one token, never the name "D".
_WORD_RE = re.compile(r"(?<![\w'\u2019])[A-Za-z][A-Za-z0-9'\u2019&.-]*")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_FRONT_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", re.DOTALL)


class SocialError(RuntimeError):
    """The drafts could not be made or were refused."""


def _front_value(front: str, key: str) -> str:
    match = re.search(rf"^{key}:\s*(.+?)\s*$", front, re.MULTILINE)
    return match.group(1).strip().strip("\"'") if match else ""


def article_text(article: str) -> str:
    """The reader-facing text the drafts may draw from: title, description and body, links as plain words."""
    match = _FRONT_RE.match(article or "")
    front, body = (match.group(1), match.group(2)) if match else ("", article or "")
    title, description = _front_value(front, "title"), _front_value(front, "description")
    body = _MD_LINK_RE.sub(r"\1", body)
    parts = [f"Title: {title}" if title else "", f"Description: {description}" if description else "", body.strip()]
    return "\n\n".join(part for part in parts if part)


def build_prompt(article: str, *, template: str | None = None, template_path: str | Path = DEFAULT_PROMPT_PATH) -> str:
    if template is None:
        template = Path(template_path).read_text(encoding="utf-8")
    if ARTICLE_TOKEN not in template:
        raise ValueError(f"social prompt template has no {ARTICLE_TOKEN} placeholder: {template_path}")
    return template.replace(ARTICLE_TOKEN, article_text(article))


def _fold(text: str) -> str:
    text = str(text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"').replace("\u201d", '"')
    for dash in ("\u2010", "\u2011", "\u2012", "\u2013", "\u2014"):
        text = text.replace(dash, "-")
    return re.sub(r"\s+", " ", text).strip().casefold()


def _digits(token: str) -> str:
    return re.sub(r"[^\d.]", "", token).strip(".")


def _has_emoji(text: str) -> bool:
    return any(unicodedata.category(ch) == "So" or 0x1F000 <= ord(ch) <= 0x1FAFF for ch in text)


def _proper_names(text: str) -> set[str]:
    """Capitalized words that do not start a sentence: the names a draft asserts."""
    names: set[str] = set()
    for sentence in re.split(r"(?<=[.!?:;])\s+|\n+", text):
        words = _WORD_RE.findall(sentence)
        for index, word in enumerate(words):
            if index == 0 or not word[0].isupper():
                continue
            names.add(re.sub(r"['\u2019]s$", "", word).strip(".'\u2019-"))
    return {name for name in names if name}


def check_against_article(text: str, article: str) -> list[str]:
    """What ``text`` states that the article does not: numbers, quotations, names, months, certainty."""
    source = _fold(article_text(article))
    source_numbers = {_digits(token) for token in _NUMBER_RE.findall(source)}
    source_words = set(re.findall(r"[a-z0-9]+", source))
    problems: list[str] = []
    folded = _fold(text)
    for token in _NUMBER_RE.findall(folded):
        if _digits(token) and _digits(token) not in source_numbers:
            problems.append(f"number {token!r} is not in the article")
    for quote in _QUOTE_RE.findall(str(text or "").replace("\u201d", '"')):
        if _fold(quote) not in source:
            problems.append(f"quotation {quote[:40]!r} is not in the article")
    for name in sorted(_proper_names(_HASHTAG_RE.sub("", str(text or "")))):
        parts = re.findall(r"[a-z0-9]+", _fold(name))
        if parts and not all(part in source_words for part in parts):
            problems.append(f"name {name!r} is not in the article")
    for tag in _HASHTAG_RE.findall(str(text or "")):
        squashed = re.sub(r"[^a-z0-9]", "", source)
        if tag.casefold() not in squashed:
            problems.append(f"hashtag #{tag} is not a name from the article")
    for month in MONTHS:
        if month == "may":
            continue  # also the verb "may"; dates with May still need their day number from the article
        if re.search(rf"\b{month}\b", folded) and month not in source_words:
            problems.append(f"month {month!r} is not in the article")
    for word in CERTAINTY_WORDS:
        if re.search(rf"\b{word}\b", folded) and word not in source_words:
            problems.append(f"{word!r} is not something the article says")
    return problems


def _style_problems(label: str, text: str, article: str = "") -> list[str]:
    problems: list[str] = []
    folded = _fold(text)
    if _LINK_RE.search(text):
        problems.append(f"{label} contains a link or web address")
    if _MENTION_RE.search(text):
        problems.append(f"{label} contains an @-mention")
    if _has_emoji(text):
        problems.append(f"{label} contains an emoji")
    for phrase in CLICKBAIT:
        if re.search(rf"(?<![\w-]){re.escape(phrase)}(?![\w-])", folded):
            problems.append(f"{label} uses clickbait ({phrase!r})")
    if text.count("!") > 1:
        problems.append(f"{label} has more than one exclamation mark")
    # A word in capitals is shouting unless the article writes it that way (NVIDIA, HLTV).
    article_caps = set(re.findall(r"\b[A-Z]{5,}\b", article_text(article)))
    shouting = [w for w in re.findall(r"\b[A-Z]{5,}\b", text) if w not in article_caps]
    if shouting:
        problems.append(f"{label} has words in all caps ({', '.join(shouting[:3])})")
    if "\n" in text.strip():
        problems.append(f"{label} spans more than one line")
    return problems


def validate(drafts: Any, article: str) -> list[str]:
    """Every reason to refuse the drafts; an empty list means they may be saved."""
    if not isinstance(drafts, dict):
        return ["drafts are not a JSON object"]
    post = str(drafts.get("x_post") or "").strip()
    reply = str(drafts.get("x_reply") or "").strip()
    bullets = drafts.get("reddit_bullets")
    problems: list[str] = []
    if not post:
        problems.append("x_post is empty")
    elif len(post) > MAX_X_POST:
        problems.append(f"x_post has {len(post)} characters (max {MAX_X_POST})")
    if not reply:
        problems.append("x_reply is empty")
    elif len(reply) > MAX_X_REPLY_TEXT:
        problems.append(f"x_reply has {len(reply)} characters (max {MAX_X_REPLY_TEXT})")
    if len(_HASHTAG_RE.findall(post)) > MAX_HASHTAGS:
        problems.append(f"x_post has more than {MAX_HASHTAGS} hashtags")
    if _HASHTAG_RE.findall(reply):
        problems.append("x_reply has a hashtag")
    if not isinstance(bullets, list) or len(bullets) != BULLET_COUNT:
        problems.append(f"reddit_bullets must be a list of {BULLET_COUNT}")
        bullets = []
    texts = [("x_post", post), ("x_reply", reply)]
    for number, bullet in enumerate(bullets, 1):
        bullet = str(bullet or "").strip()
        label = f"bullet {number}"
        if not MIN_BULLET <= len(bullet) <= MAX_BULLET:
            problems.append(f"{label} has {len(bullet)} characters (allowed {MIN_BULLET}-{MAX_BULLET})")
        if _HASHTAG_RE.findall(bullet):
            problems.append(f"{label} has a hashtag")
        texts.append((label, bullet))
    for label, text in texts:
        if not text:
            continue
        problems.extend(_style_problems(label, text, article))
        problems.extend(f"{label}: {problem}" for problem in check_against_article(text, article))
    return problems


def assemble(drafts: dict, *, slug: str, title: str, url: str, model: str | None, family: str | None,
             now: dt.datetime) -> dict:
    """The saved record: the model's text with the live URL and the Reddit title added by code."""
    reply_text = str(drafts["x_reply"]).strip()
    bullets = [str(bullet).strip().lstrip("-*\u2022 ").strip() for bullet in drafts["reddit_bullets"]]
    return {
        "slug": slug,
        "url": url,
        "x_post": str(drafts["x_post"]).strip(),
        "x_reply": f"{reply_text}\n{url}",
        "reddit_title": title,
        "reddit_body": "\n".join(f"- {bullet}" for bullet in bullets) + f"\n\nFull story: {url}",
        "reddit_bullets": bullets,
        "model": model,
        "family": family,
        "made_at": now.astimezone(dt.timezone.utc).isoformat(timespec="seconds"),
    }


def make_drafts(
    article: str,
    *,
    slug: str,
    title: str,
    url: str,
    generate: Callable[..., Any],
    now: dt.datetime,
    prompt_path: str | Path = DEFAULT_PROMPT_PATH,
) -> dict:
    """One writer-role call, checked by :func:`validate`; raises :class:`SocialError` when refused."""
    prompt = build_prompt(article, template_path=prompt_path)
    generation = generate("writer", prompt, json_schema=SCHEMA)
    problems = validate(generation.value, article)
    if problems:
        raise SocialError("; ".join(problems))
    return assemble(generation.value, slug=slug, title=title, url=url,
                    model=getattr(generation, "model", None), family=getattr(generation, "family", None), now=now)


def save(record: dict, social_dir: str | Path) -> Path:
    path = Path(social_dir) / f"{record['slug']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def load(path: str | Path) -> dict | None:
    """A saved record, or None when missing or unreadable (an announcement never fails on it)."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    needed = ("x_post", "x_reply", "reddit_title", "reddit_body")
    if not isinstance(record, dict) or not all(isinstance(record.get(key), str) and record[key] for key in needed):
        return None
    return record
