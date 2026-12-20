---
name: gx-evergreen-guide
description: Draft a GamersXpress evergreen guide by hand — an Indian hardware buying guide, a PC optimization or error fix, or a living explainer — straight into src/content/articles/ with format guide, cited sources, a cover, a Discover-ready hero and its crops. Use when asked to write, update or refresh a guide, buying guide, fix or explainer (not daily news, which the pipeline writes).
---

# GamersXpress evergreen guide

Guides are written in a session with the owner, not by the news pipeline, so the pipeline's fact checker never sees them. You are the fact checker: every claim must trace to a source you read. Read `AGENTS.md` first; its rules win over this file. Never commit or push without the owner's OK.

## 1. Agree the guide first

Before writing, confirm with the owner in a few lines: the reader's question (the search it answers, e.g. "best graphics card under ₹40,000 in India"), the category (`hardware`, `pc`, `tech`, `playstation`, `xbox`, `nintendo` or `gaming-news`), the slug, and the sources you will use. One guide per session.

## 2. Sources and facts

- At least two sources in `sources`, read in full in this session: manufacturer spec pages, official support or patch notes, official Indian store listings, and reputable outlets. Never fetch a site that `pipeline/config.yaml` marks `fetch: false`, and never work around a block.
- **Prices:** in INR (₹, Indian digit grouping: ₹1,29,999 or ₹32,999), each from a source you read today, and written with the date: "₹32,999 on Amazon India as of 20 December 2026". Only confirmed prices appear as fact (`src/pages/editorial-policy.astro`); a leaked or expected price is left out. Never invent a price, a discount or a stock status.
- **Specs:** from the manufacturer's own page where it exists. Copy units exactly (8 GB GDDR7, 165 Hz, 750 W).
- **Fixes:** a step goes in only when an official source or two independent sources give it. Never suggest disabling security software, editing the registry without a backup step, or downloading from unofficial sites.
- **Rumors:** never stated as fact (AGENTS.md). A guide about something unreleased waits.
- Before you finish, check every sentence with a number, price, spec or claim against the source it came from, one by one. Remove what you cannot trace. This is the check the editorial policy promises for every article.

## 3. Write the article

File: `src/content/articles/<slug>.md`. Front matter must match `src/content.config.ts`:

```yaml
---
title: Best graphics cards under ₹40,000 in India   # max 65 characters, no clickbait
description: ...                                    # 70-160 characters, says what the reader gets
pubDate: 2026-12-20 14:30:00+00:00
updatedDate: 2026-12-20 14:30:00+00:00             # always set; change it on every refresh
category: hardware
format: guide                                       # required: marks it as a guide
tags: [graphics-cards, buying-guide, india]
entities: [Nvidia, AMD]
sources:
  - name: Nvidia
    url: https://...
  - name: ...
image: /covers/<slug>.webp
imageAlt: GamersXpress cover image for "<title>" with the Hardware label.
hero: ...                                           # set by the images command in section 4
---
```

Body:
- Open with two or three sentences that answer the question directly. No "In this article" preamble.
- Clear `##` sections named for what they hold ("Best pick under ₹30,000", "How to fix error 0xc000007b"), with `###` under them only where needed. No `#` H1 (the page title is the H1), and never skip a level.
- A Markdown comparison table where readers compare options (model, price, key specs, best for). Keep it to 3-6 columns; every cell needs a source.
- Numbered lists for fix steps, one action per step.
- End with "How we chose" or "Before you buy" when it helps: the method in plain words, and when prices were checked.
- At least 200 words (`npm run check`); usually 800-1,500. Write for India: INR, Indian stores, local power and warranty notes where the sources give them.
- Internal links only to related GamersXpress articles, never to platforms, stores or generic words (`data/link-blocklist.json`) or empty categories. External links go in `sources`, not in the body.
- No ads, affiliate links or tracking parameters (AGENTS.md).

## 4. Pictures

1. **Cover** (1200x630, title drawn in): `python -c "from pipeline.cover import render_cover; print(render_cover('<title>', '<category>', slug='<slug>'))"` writes `public/covers/<slug>.webp`. Redo it whenever the title changes.
2. **Hero** (a real picture at least 1200 px wide, so Discover can show it large): a manufacturer press-kit image, a Steam store image, or a Wikimedia Commons photo with an allowed license (`pipeline/config.yaml` `allowed_licenses`). Never a random web image, a logo or a render you cannot credit. Attach it with:
   `python -m pipeline.images add --article src/content/articles/<slug>.md --file <picture> --alt "<what it shows>" --credit "<owner>" --license "<license>" --source-url <page>`
3. **Crops:** `python -c "from pipeline.images import write_crops; print(write_crops('public/images/<slug>.webp'))"` writes the 16:9, 4:3 and 1:1 files. An empty list means the picture is too small: find a bigger one.

## 5. Check

Run `npm run build`, `npm run check`, `npm run check:seo` and `npm test`; all must pass. Then open the page in the dev server (`npm run dev`, use the port it prints) and look at the table on a narrow window.

The page is published as a `NewsArticle` with `datePublished`, `dateModified` (from `updatedDate`) and the named author, like every article: the Discover rules in AGENTS.md require it, so do not change the JSON-LD for guides.

## 6. Publish

Show the owner the title, description, sources and the sentences with prices, and ask before committing. Commit the article, `public/covers/<slug>.webp`, `public/images/<slug>.webp` and its three crops in one commit (`Guide: <title>`), then fetch, rebase and push to `main` after the owner's OK.

## 7. Refresh

Guides are living pages. To refresh one, re-read its sources, update prices (with the new "as of" date), specs and steps, set `updatedDate` to now, and regenerate the cover if the title changed. Never change `pubDate` or `slug`. The nightly audit fixes only wording in guides and never touches their prices, specs or tables (`checks/audit-guard.mjs`), so those change only here.
