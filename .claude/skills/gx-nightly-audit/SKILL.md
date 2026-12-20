---
name: gx-nightly-audit
description: Nightly copy audit of GamersXpress articles published in the last 24 hours — writing errors, unsupported claims, bad links and captions — fixed as wording-only edits in one pull request, merged after a code guard and Site check pass. Use when the scheduled audit runs, or when asked to audit recent or named articles.
---

# GamersXpress nightly audit

You check what the pipeline published and fix wording problems a careful editor would catch. You do not rewrite articles and you never add a fact. Everything you change goes into one pull request, which you merge yourself only after the checks in section 5 pass; the owner gets its body on Telegram as a receipt. Read `AGENTS.md` first; its rules win over this file.

## 1. Pick the articles

- Default: every file in `src/content/articles/` whose `pubDate` is within the last 24 hours (UTC). Find them with `git log --since="24 hours ago" --diff-filter=A --name-only -- src/content/articles`.
- When the request names articles (slugs or titles), audit exactly those instead.
- No articles: stop and report "nothing published in the last 24 hours". Open no pull request.

## 2. Check each article

Read the whole file: front matter, body and the cited `sources`. For each problem, note the exact sentence.

1. **Title.** Cut off mid-phrase ("... is available on Xbox Game Pass starting"), wrong casing ("the next Halo Game"), or a name broken by the 65-character limit.
2. **Repetition.** The same fact stated twice, or several sentences opening the same way.
3. **Broken names.** One name split, misspelled or written two ways ("Methodical" / "Methodical Games", "ARC Raiders" / "Arc Raiders").
4. **Speakers.** A quote or statement credited to someone the article never introduces (a bare surname, "the developer").
5. **Unsupported claims.** A sentence that says more than its sources: a reason, effect, prediction, a dropped hedge ("will" where a source says "plans to"), or commentary.
   - **Facts sheet first.** The Pipeline run that published the article saved its facts sheet: find the run (`gh run list --workflow Pipeline --limit 20`; the one that finished just before the `Publish:` commit), then `gh run download <run id>` into a temporary folder and read `data/facts/<id>.json` (each claim with its value, kind and origin). A sentence that matches a claim's value with the same hedge is supported.
   - **Then the sources**, only for what the facts sheet does not settle: the pages in the article's `sources`. Do not fetch a site that `pipeline/config.yaml` marks `fetch: false`, and never work around a block or a refusal (Polygon refuses automated fetches).
   - If neither settles a claim, report it instead of changing it.
6. **Links.** Internal links that are off-topic, half a name ("[Call of](...) Duty"), point to an empty category, or break `data/link-blocklist.json` (never link platforms, stores or generic words).
7. **Captions and alt text.** A `hero.alt` or `hero.credit` that does not match the picture's source page, or alt text that names the wrong game.
8. **Code checks.** Run `npm ci` if needed, then `npm run build`, `npm run check` and `npm run check:seo`. Anything they flag for these articles is a finding.

## 3. Fix, within these limits

- **Allowed:** delete a repeated or unsupported sentence; merge two sentences that repeat each other; fix a name, casing, punctuation or grammar; add a speaker's full name and role *only* when the article's own sources name them; remove or correct a bad internal link; fix a caption or alt text from the picture's source page.
- **Never:** add a fact, number, date, price, quote or source; change a hedge into certainty; change `pubDate`, `slug`, `category`, `sources`, `image` or `hero.src`; delete or rename any file; touch `src/` outside `src/content/articles/`, or anything in `pipeline/`, `prompts/`, `data/` or `public/`.
- **Evergreen guides** (front matter `format: guide`, written with the `gx-evergreen-guide` skill): fix wording only. Never change, move or delete an INR price, a hardware spec (memory, clocks, wattage, refresh rate, model names), a comparison table or any table row, or the line that carries one, even to fix grammar in it. Report a problem there under "For the owner" instead. `checks/audit-guard.mjs` refuses the merge if such a line changes.
- **Titles:** the cover image has the title drawn into it, so do not change a title. Report a bad title in the pull request for the owner instead.
- **Body length:** the body must keep at least 200 words. If a fix would take it under, report the problem instead of fixing it.
- Every edited article gets `updatedDate:` set to the current time in UTC, to the minute (`2026-12-20 18:00:00+00:00`, the same format as `pubDate`), added right after `pubDate`.
- After editing, rerun `npm run build` and `npm run check`; both must pass. If they fail and you cannot fix it within these limits, revert that article and report it.

## 4. Report

- **Something changed:** create branch `audit/<YYYY-MM-DD>` (the IST date), commit only the edited article files with the message `Audit: <YYYY-MM-DD>`, push the branch and open a pull request titled `Audit: <YYYY-MM-DD>`. Never push to `main`; the pull request is the only way in.
- The pull request body has three parts:
  1. **Fixed:** one line per change: article, the old text, the new text, and why (with the source URL for a claim fix).
  2. **For the owner:** problems found but not fixed (titles, unreadable sources, anything over the limits).
  3. **Checks:** the result of `npm run build`, `npm run check` and `npm run check:seo`.
## 5. Merge (owner-approved 2026-12-20)

Merge your own pull request only when every step below passes; otherwise leave it open, say why in a pull request comment, and stop. Never use `--admin`, never merge any other pull request, never push to `main`.

1. **Guard:** on the audit branch, `git fetch origin main` and run `node checks/audit-guard.mjs origin/main`. It must print `audit-guard: OK`. It refuses any file outside `src/content/articles/`, an added, deleted or renamed file, a front-matter change other than `updatedDate`, `hero.alt` and `hero.credit`, a missing `updatedDate`, an added number, link or quotation, and a body under 200 words, and, in a guide, any changed line with an INR price, a hardware spec or a table row.
2. **Your own rules:** confirm again that every change is wording-only under section 3 and adds no fact the guard cannot see (a name, a claim, a dropped hedge). If you are unsure about any change, do not merge.
3. **Site check:** `gh pr checks <number> --watch --fail-fast` must end with every check passing. A failed or cancelled check means no merge.
4. **Merge:** `gh pr merge <number> --squash --delete-branch --match-head-commit <the branch's HEAD sha>`. The repository has no auto-merge and no required checks, so `--auto` would merge at once: never use it.

The merge sends the pull request body to the owner's Telegram (`.github/workflows/audit-notify.yml`), so it must stand on its own as the receipt.

- **Only findings, no fixes:** open no pull request; put the "For the owner" list in your final message.
- **Nothing found:** say so in one line. Open no pull request.

Show times in IST, 12-hour (8:48 PM IST).
