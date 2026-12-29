# GamersXpress: Project Plan

Reference for humans and coding agents. Read this before any pipeline work and follow it. If a task conflicts with this plan, say so instead of improvising.

## 1. Goal

Relaunch gamersxpress.com as a gaming news publication plus a small set of browser tools. Publishing is automated, but the content must be useful, original, and fact-checked. This is not an RSS-rewrite site.

Topics: gaming news, PC, PlayStation, Xbox, Nintendo, hardware, gaming tech (NVIDIA/AMD/Intel, handhelds, VR/AR, AI in gaming, engines), and esports, covered globally.

## 2. Audience and regional rules

- One English site (US English spelling), plain language, no regional versions, no hreflang.
- Global audience, with US, UK and India as the main readerships. Region is expressed through tags and entities, never separate sections or categories.
- Prices and availability: record per region only when an official or reputable source confirms them; otherwise state they are unconfirmed. Never convert currencies in articles.
- Release and event times: stored as UTC and rendered by a time component in PT/ET, BST and IST. Models never convert times.
- Sources include UK and Indian outlets and official regional pages.
- No cookies for analytics; add a privacy policy page.

## 3. Principles

1. **Quality over volume.** Start at 2-4 articles per day. Never publish to hit a number.
2. **Code decides, models assist.** SEO output, checks, and publish gates are deterministic code. Models only write text (articles, titles, descriptions, alt text, social post drafts) and extract facts.
3. **Facts first.** The writer sees only a verified facts sheet, never the source articles' prose.
4. **Writer and verifier are different model families.** If the writer's family is unknown or no different-family verifier is available, the run fails and publishes nothing.
5. **When unsure, publish nothing.** Any failed gate, rate limit, or provider outage means skip the run.
6. **Rumors are labeled or skipped.** Never state a rumor as fact. Only confirmed pricing and availability appear as fact.
7. **No secrets in the repo.** API keys live in GitHub Secrets and local `.env` (gitignored).
8. **Free by default.** No paid services without an explicit decision.

## 4. Architecture

```
gamersxpress.com (DNS on Cloudflare, registrar GoDaddy)
  -> Cloudflare Workers (static assets, not Pages)
  -> Astro site (static output, no server code, no database)
  -> GitHub repo (content is Markdown files)
  -> GitHub Actions (pipeline, checks, reports)
```

Two sections on one site:

- `/news`, `/category`, `/topic`: article content (automated pipeline)
- `/tools`: static pages with client-side JavaScript. No server calls. The pipeline never touches them.

## 5. Repo layout

```
AGENTS.md                  agent rules (short)
docs/PLAN.md               this file
astro.config.mjs           site: https://gamersxpress.com
src/
  content.config.ts        glob loader + Zod schema (import z from astro/zod)
  content/articles/*.md    published articles
  components/SEO.astro     meta, canonical, OG, Twitter
  components/JsonLd.astro  Organization, WebSite, NewsArticle, BreadcrumbList
  pages/                   home, news/[id], category/[category], topic/[entity],
                           tools/, search, about, editorial-policy,
                           ai-disclosure, corrections, contact
pipeline/
  config.yaml              sources, trust tiers, role->provider/model map, caps
  providers.py             generate(role, prompt) with fallback chain
  ingest.py                fetch feeds
  cluster.py               dedupe and cluster
  score.py                 pick the story
  gather.py                fetch source text
  facts.py                 build and validate facts sheet
  write.py                 generate article from facts sheet only
  verify.py                independent claim check
  seo.py                   title, description, slug, tags, entities, alt text
  link.py                  internal links
  publish.py               gates, commit or draft
prompts/                   model prompt templates (writer.md, plus prompts/README.md)
checks/                    quality-gate scripts and their tests
data/
  seen.json                covered story clusters
  candidates/              per-run scored candidates
  facts/                   facts sheets (one per article id)
  topic-performance.json   fed by weekly Search Console report
drafts/                    articles that failed gates (never deployed)
.github/workflows/         publish.yml, site-check.yml, weekly.yml
```

## 6. Article schema

Collection `articles` (`src/content.config.ts`, glob loader over `src/content/articles/**/*.md`). URLs use `entry.id`.

| Field | Type |
|---|---|
| title | string, 65 characters max |
| description | string, 70-160 characters |
| pubDate | date |
| updatedDate | date, optional |
| category | enum: gaming-news, pc, playstation, xbox, nintendo, hardware, tech, esports |
| tags | string[] |
| entities | string[] (for example NVIDIA, PS5, Xbox, Nintendo Switch 2) |
| sources | {name, url}[], at least 2 for published articles |
| image | string path, optional |
| imageAlt | string, required if image is set |

## 7. Pipeline stages

Each stage reads and writes JSON files so it can be tested alone. A run publishes at most one article.

1. **Pause check.** Stop if `PAUSED=true` or today's published count reached `DAILY_CAP`.
2. **Ingest.** Fetch RSS from `config.yaml` sources. Tier 1: official sources (NVIDIA, AMD, Intel, PlayStation Blog, Xbox Wire, Nintendo, Steam, Epic, Valve, studio blogs). Tier 2: reputable outlets. Include Indian gaming and esports sources.
3. **Dedupe and cluster.** Normalize URLs, group items about one story using fuzzy title match plus entity match. Skip clusters in `data/seen.json` (with a cooldown window). An item's age is always measured from its `published` time at the current run, never from the age stored when it was fetched; items in the carried-over pool past `freshness.stale_after` are dropped. A cluster the facts stage found unconfirmed is skipped for `cluster.failed_cooldown_hours`, and after `cluster.unconfirmed_max_attempts` (2) such verdicts for the same member set it is not tried again (owner-requested 2026-12-22: unchanged sources were retried every 24 hours and failed the same way). A new source changes the cluster id and gives the story a fresh try; fetch and readiness shortfalls never count toward the limit. When the confirmation rules change (`cluster.CONFIRMATION_RULES`, bumped by hand with any facts-stage change that can confirm more stories), a story held as unconfirmed under the old rules gets one more try, past the limit and the cooldown, in a slot fresh stories leave empty (owner-requested 2026-12-26).
4. **Score.** Official source present, number of independent outlets, category fit, recency, performance hints from `data/topic-performance.json`. Pick the top cluster above a minimum score, otherwise end the run. Before clustering, items whose headline matches `score.exclude_title_patterns` or whose link path matches `score.exclude_url_patterns` are dropped, so a non-news format never takes a candidate slot: promos and deals, reader polls ("What are you playing this weekend?"), year-end lists ("Top 10 games of 2026", Eurogamer's `-best-of-2026` essays; sales charts are kept), guides, loadouts and trackers (owner-requested 2026-12-22, checked on 625 live items with no news among the matches). Game code pages ("... codes (December 2026)"), numbered "must-play" lists, "best ... games of 2026" lists and "what time ..." posts are dropped too (owner-approved 2026-12-26; 24 matches in 1,329 live items, none of them news). Reviews, previews and hands-on pieces are dropped the same way (`score.exclude_review_title_patterns`, `score.exclude_review_url_patterns`; owner-requested 2026-12-23, replacing the 2026-11-05 choice to cover reviews), because a review's headline claim is an opinion and never confirms -- except from an outlet trusted for `own_tests`, which can confirm its own benchmarks (stage 6). `/features/` links are kept because trusted outlets publish interviews there.
   Single-source fallback (owner-requested 2026-12-04): for a category in `score.single_source_fallback.categories` (esports) that has had no article for `after_hours` (12), up to `max_candidates` stories from one outlet trusted for its own first-hand work (`sources[].trusted_for`) are tried after the normal candidates, at `min_score`. Such a story needs one source and one owner at gather, readiness and the publish gate, and is written only when the facts stage confirms it with the `trusted-outlet` rule (stage 6); anything else stays unconfirmed. Stories with two or more sources are never affected.
5. **Gather.** Fetch full text of every source in the cluster. Respect robots.txt. Source text is for facts only. Before any model call, a story needs at least `gates.min_sources` sources with readable body text; an official (tier-1) page that was fetched but held no readable body (Xbox Wire builds its articles with JavaScript) also counts, but only next to at least one source with text (owner decision, 2026-11-29). Sites that block downloads stay headline-only (`fetch: false`); they are never worked around. Official-link sources (owner-requested 2026-12-22): a link inside a fetched article to an official site -- any tier-1 source's site, or an entry of `official_sites` in `config.yaml` (publishers' and studios' own sites with no feed) -- is fetched as an extra source when its URL or link text shares a word with the story title and it is not a homepage or site chrome (login, legal, shop); at most `gather.max_official_links` (2) per story, robots.txt respected. Re-attribution credits each to the site that owns its domain at tier 1, and an unconfigured domain to tier 3. Such a page confirms a story only through the normal tier-1 rule: the page itself must state the headline claim (stage 6).
6. **Facts sheet.** Extract claims as JSON: claim, value, source URLs, origin (who produced the claim, or `unstated`), affiliation (the organization a person speaks for, when stated), and kind (`confirmed`, `reported`, `estimate`, `statement`, `rumor`, `opinion`). The cluster seed is its newest member (its headline becomes the cluster title passed to `facts()` as `title`); one claim per cluster is marked `central: true` (the claim that restates that seed headline). Merge duplicate claims: claims group by shared claim text, or by a shared date/figure and overlapping topic words (value-based merging when claims share key dates/numbers). For value-based merging, require at least one shared numeric token or at least two key tokens, and the topics must overlap; dates like "13th to 20th October" and "October 13" merge, but "October 12" and "October 13" do not merge on month alone. Join origins and affiliations across sources, keep the weakest kind and hedge words (including hedges like `could`, `may`, `might`, `possibly`, `hopes to`, `not a promise`). Confirm only the central claim: confirmed when a tier-1 source states it, or at least two independent attributed origins support that same claim; only `confirmed`/`reported`/`estimate` kinds count (a rumor, an opinion or a `statement` never confirms a story). Origins supporting any other claim never count. Two origins from the same single article never count as two; an executive producer and the studio they work for count as the same origin via `affiliation` when stated, or when a source's own text states the link ("Bloomberg's Jason Schreier", "Jez Corden of Windows Central"; added 2026-11-29). Outlets repeating the same origin count as one; one origin contained in another counts as one. Tier 3 never counts toward confirmation. `facts.allow_single_origin_attributed` (default false) also lets a single attributed origin confirm the central claim. `statement` is a company or person's statement about a plan, possibility, intention or survey result; it is never labeled `confirmed`, must be attributed to its origin (or outlet when `unstated`) and keeps hedges. A quote is credited by a cue that names its speaker: in the attribution sentence, or, when the extractor gave none, by the one cue in the quote's own paragraph, or by the sentence just before a paragraph that is nothing but the quotation (added 2026-11-30). An origin counts only if its name appears in the gathered text of the source that states it, aliases are canonicalized through data/origins.json, and an origin that fails this check is treated as unstated. The `affiliation` is dropped when its source text never names it. A cue only names a source when its capture is a proper source name: a definite or possessive back-reference ("the company", "the studio") resolves to the nearest organization already named in the paragraph, a document ("blog post", "statement") or product ("Launcher", "Wine") is never a source, a clause subject may carry a later clause ("Epic Games vibe codes ..., claims ..."), and a lead such as "via" or "in an interview with" never makes a product or an outlet the source. A URL the owner sends with `/blog` is credited to the configured outlet that owns its domain (tier, owner and `fetch` rule), like a feed link; an unconfigured domain stays tier 3.
   An organization's own announcement (a "first-party" story) can also confirm without a tier-1 source: when at least `facts.min_first_party_sources` (default 2) independent sources (distinct owners) each attribute the central claim to the same organization in their own text, the central claim is confirmed with rule `first-party`. Organizations are recognized from `data/orgs.json`, a corporate suffix, or an announcement verb, and are never downgraded as a product or title; each organization's aliases resolve to its canonical name, so the sheet, the confirmation block and the writer never see a short form like `Epic` where the canonical name is `Epic Games`. Another source's claim corroborates the central fact when the Jaccard overlap of their content words (claim text plus value) reaches `facts.corroboration_overlap` (default 0.5), no figures or dates contradict, and it names a primary entity; a corroborating version counts as that source stating the central fact (it can supply an origin for the two-origins and first-party rules) and is recorded from that source's own value, origin and kind, never folded into the central wording. To keep one story from spending the whole model budget, extraction reads at most `score.max_sources_per_candidate` (default 3) sources per candidate, chosen by tier first, then one per distinct owner, then by text length, and the model-call budget is checked before each source; a budget that stops extraction mid-candidate leaves the story `incomplete` without remembering it as failed, so it is tried again next run. An outlet's own words also credit the company (owner-approved 2026-12-26): a headline that opens with "<company> confirms/announces" credits that company with the claim the headline states (same content words, no extra numbers), and a post whose opening news is followed within three sentences by "The milestone/news/announcement was announced by <known organization>" credits that opening claim. When a claim from a person carries no affiliation, the one organization the source says they founded, head or lead is used (never a former role). A known product, a rumor-kind claim and a name outside `data/orgs.json` without a corporate suffix gain nothing from these where the extractor named no speaker, and `facts.min_first_party_sources` distinct owners are still required. An official link keeps its own page title, and its claims are on topic when that title (two words or more) is named in the article text of two independent owners; the page must still state the headline claim to confirm the story.
   A person speaks for their organization when the claim's own evidence names it next to them, or when the same source says, in one sentence, that they founded, head or lead it ("Absurd Ventures, the company founded by Dan Houser"; "Rockstar boss X"). A "former" or "ex-" role never counts (2026-12-02: a founder's press release was held as a relayed report).
   Trusted outlets (owner-requested 2026-12-02): a tier-2 source with `trusted_for` in `config.yaml` confirms the central fact alone when it is that outlet's own first-hand work, and only then: `interviews` (a named person or organization told that outlet; written as their words, "X told <outlet>"), `own_tests` (its own benchmarks, in its own voice) or `match_results` (a match score it records). A rumor or opinion never counts, a tier-3 page never counts, and what the outlet relays from others still needs the rules above, so leaks never confirm alone. Tier 1 stays the companies' own sites. Within a tier, stories from trusted outlets are picked first. Rule label: `trusted-outlet`.
   Matching figures (owner-approved 2026-12-26; `facts.matching_figures`): a story every rule above leaves unconfirmed is confirmed when two tier-1 or tier-2 outlets with different owners state exactly the same date, price or count for the central fact, even when neither names who announced it (PC Gamer and GamingOnLinux both gave June 30, 2027 for Squadron 42). Each claim must be `confirmed` or `reported`, state the figure itself and hold it in its own verbatim sentence; the central claim may add no figure of its own, and no accepted claim may give another date. It never applies to rumor or hedged wording ("leak", "reportedly", "it seems", "could"), a relayed report ("according to", "via"), a figure credited to a person or an analyst firm, news about a person's life, job or conduct, or two articles where one names the other outlet or both name the same third outlet. The article still passes the verifier and every gate. Rule label: `matching-figures`.
   A claim that repeats the headline and cites no sentence is given the body sentence that states it (at least half its content words, no negation), credited to a known organization only when that sentence makes it the subject of an attribution cue (added 2026-12-26).
   Each claim's `source_url` is set in code to the URL of the extraction call that produced it, so a misspelled or truncated model URL never reaches the sheet. `facts.confirmation_mode` selects how the central fact is confirmed: `legacy` uses only the origin/tier/first-party rule above; `shadow` (default) lets that rule decide while also computing and storing the evidence verdict beside it; `evidence` lets the evidence verdict decide. In `shadow`/`evidence` a single extra `verifier`-role call groups the pre-merge claims -- it sees only claim ids, source ids and clipped labels, and its family is excluded from the extractor's where possible -- and its accepted and dropped groups are stored in the sheet's `fact_groups` block (accepted cross-source groups, dropped groups with a reason, and the id/label list shown to the grouper). In code a group is accepted only when its ids exist, it draws from at least two distinct sources, its members share a primary entity, no figures or dates conflict and no `rumor`/`opinion` is mixed with a `confirmed` claim; a group mixing two different facts (a sales milestone and a layoff) is dropped. The evidence verdict then reads only the stored per-claim `evidence` (`ok` true, so the quote is verbatim, the speaker is grounded and neither anonymous, the outlet itself nor a product; a person whose full name is in the story title, such as "Jensen Huang Tells Congress ...", is not a product when the source makes that name the subject of an attribution cue): tier-1 states the headline claim, else `first-party` when at least `facts.min_first_party_sources` distinct owners each carry a verified central-group claim from the same organization, else `two-independent-origins` for two distinct named speakers from two distinct owners, else `unconfirmed` with a plain reason. Owners count once, so two outlets with one owner count as one. A bare role ("the developer") is not a named speaker: it counts as the one organization its own source names before it, or not at all. The grouping call counts against `score.model_call_budget` (raised to 20) and is skipped when fewer than two sources contributed or the budget is spent; a grouping transport, model or schema failure records the reason, leaves every claim as its own group and never fails the candidate. Every sheet carries the deciding `confirmation` block; in `shadow` it also carries `confirmation_legacy` and `confirmation_evidence` and logs one `INFO` line per candidate with both verdicts and `DISAGREE` when they differ.
7. **Write.** Input: facts sheet only. Output: original article covering what happened and, only when the facts sheet supports them, why gamers should care and context (for example previous generation comparison). The "why gamers should care" and "context" sections are optional (owner decision, 2026-11-28): a section the facts cannot fill is omitted, never padded with the writer's own commentary, which the verifier rejects. Unconfirmed claims are hedged in the same sentence as the claim (`prompts/writer.md` rule 8); there is no separate "what is unconfirmed" section. These parts are flowing paragraphs, not fixed headings (owner, 2026-12-17): the body opens with the lead paragraph, a `##` heading is used only when it names its content ("Robot Masters", "Editions and pricing"), and template labels such as "What happened", "Why gamers should care" or "Context and comparison" are removed in code before the gates (`gaterepair.drop_template_headings`), their text kept. Record every source (name and URL) in the front matter `sources` field; the page template renders the Sources section from that front matter, so the writer must not generate a duplicate Sources section in the Markdown body.
   Editor pass (owner-approved 2026-12-04, `editor.enabled`): one more `writer`-role call (`prompts/editor.md`) copy-edits the draft from the same facts sheet: it merges repeated facts, fixes split or inconsistent names and awkward wording, names a speaker the draft never introduced (or deletes the sentence) and deletes unsupported commentary; it adds no fact. When the draft copies source wording over the publish gate's limit, code lists those sentences for it to reword in the same call (2026-12-29). Code (`write.validate_edit`) refuses an edit that changes the front matter, adds a number, a name or a quotation, keeps under 70% of the body or grows it over 5%, and one from a different model family than the draft; a refused or failed edit keeps the draft, and the editor never fails a run. The verifier (stage 8) checks the edited text.
8. **Verify.** A different model family checks each claim in the draft against the facts sheet; a clause fails when it asserts more than the facts (`exceeds_facts`, such as a dropped hedge or an added reason), while a clause that only states less than its fact passes and is recorded as a note. Code also checks that every number, price, date, and spec in the article appears in the facts sheet ("PlayStation 5" and "PS5" are one name, 2026-12-26). A statement must name its speaker; "He said" or "The studio added" counts only right after a sentence in the same paragraph that credits that speaker, with no second possible speaker named (2026-12-26). A flagged sentence reaches the writer with the rule it broke (a relative-time word, a missing speaker), a repair may drop the story's own outlets' names, and a quotation is never cut in half by a deletion (2026-12-26). A repair reply that leaves out the front matter gets the draft's own back before it is checked. Any unsupported claim fails the run. Before failing, one `writer` repair may rewrite or delete just the flagged clauses and the draft is verified again; if sentences are still rejected, code deletes exactly those sentences (`safety.delete_unsupported`: never the lead, never a sentence that states the central claim -- an article without its news fails instead (2026-12-22, after the Halo headline sentence was cut) -- and never more than a third of the body) and verifies once more. A deletion that leaves the body under the word floor (`content_limits.min_words`) is refused when the lengthen pass is off; when it is on (owner-approved 2026-12-19, after a draft was rejected at 193 words with unused facts left), the deletion goes ahead, the trimmed draft is verified, and the word floor is then its only possible gate failure, so the lengthen pass (stage 11) runs on it. The floor itself is unchanged: a draft that still has fewer than 200 words after the lengthen pass is rejected.
9. **SEO.** Generate title, description, slug, tags, entities, and image alt text. Code validates lengths and formats.
10. **Internal links.** Match entities and keywords against existing articles. Link first mentions only, 3-5 links max, plus a related-articles block.
11. **Quality gates** (section 9). Lengthen pass (owner-approved 2026-12-12, `safety.lengthen_short_drafts`): when the body word floor is a verified draft's only gate failure, one `writer`-role call (`prompts/writer-lengthen.md`) may add sentences stating facts the draft left out. Code (`write.validate_lengthen`) refuses any other change: edited, moved or removed sentences, a new heading, front-matter changes, or growth beyond the floor plus 60 words. The whole draft is then verified again (stage 8) and the gates re-run; a refused or rejected lengthen keeps the original failure. This also covers a draft that went under the floor only because stage 8 deleted unsupported sentences (owner-approved 2026-12-19): order is delete, verify, gates, lengthen, verify, gates.
12. **Publish.** Pass: commit to `main`. Fail: write to `drafts/` and open an Issue.
13. **Social drafts** (owner-approved 2026-12-20, `social.enabled`): after a publish, one `writer`-role call (`prompts/social.md`, about $0.001 an article) reads only the published article and writes an X post (no link), the text of its first reply, and three Reddit bullets. Code (`social.validate`) refuses drafts over the length limits (X post 260 characters, reply text 200, each bullet 40-220), with a link, an @-mention, an emoji or more than two hashtags, with clickbait phrases, or with a number, quotation, proper name or month the article does not contain; "confirmed" or "official" only when the article says so. Code adds the live URL to the reply and below the bullets, and uses the article title as the Reddit title. Drafts are saved as `data/social/<slug>.json` and travel in the same publish commit or draft pull request; unpublishing removes them. A failed or refused call saves nothing and never fails the run. Nothing is posted automatically: the Announce workflow sends the drafts to the owner on Telegram, who posts them by hand.

## 8. Providers and models

Code calls `generate(role, prompt)`. Model names and provider order are read from `pipeline/config.yaml` and never hardcoded, because free-tier eligibility changes.

| Role | Purpose | Default provider |
|---|---|---|
| fast | scoring, extraction, SEO text | Cerebras or Groq (Gemini Flash while starting) |
| writer | article generation | Claude Haiku (Anthropic), Gemini Flash as backup. Owner decision, 2026-11-29: a paid service (principle 8), about $0.004 an article, chosen after an offline replay in which 13 of 14 archived stories passed the verifier. gpt-oss no longer writes. |
| verifier | independent claim check | Mistral |

Fallback: next provider in the list for that role; last resort OpenRouter free models. If the verifier's providers are all unavailable, skip the run. Never publish unverified. Writer and verifier are different model families. If the writer's family is unknown or no different-family verifier is available, the run fails and publishes nothing.

Secrets: `GEMINI_API_KEY`, `MISTRAL_API_KEY`, optional `GROQ_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`. Treat free tiers as possibly logged or used for training: never put secrets or private data in prompts. Limits differ by provider and change often; check each provider's dashboard.

The verifier's family must differ from the writer's actual family on every run; if none is available, skip the run

## 9. Quality gates (code, always run)

An article must pass all of these to publish:

- Frontmatter matches the schema
- Title at most 65 characters; description 70-160 characters
- Exactly one H1; heading levels do not skip
- Body at least 200 words (`content_limits.min_words` in `pipeline/config.yaml`; lowered from 300 by the owner)
- At least 2 sources, all cited and linked in the article
- Image alt text present when an image is set
- Text overlap with source articles below threshold (n-gram check)
- No duplicate slug or title; no near-duplicate of an existing article
- All links resolve
- No banned filler phrases
- Verifier passed

Site-level checks on every push: build, Lighthouse CI, linkinator, and a scan of `dist/` for one H1, a canonical tag, and parseable JSON-LD on every page. If a check fails after an article commit, revert that commit and open an Issue.

## 10. Technical SEO (generated in code, not by models)

Title, meta description, canonical URL, Open Graph and Twitter cards, JSON-LD (Organization, WebSite, NewsArticle with author and publisher, BreadcrumbList), XML sitemap, robots.txt, RSS feed, image alt text, heading structure, internal links, fast static pages. Trust pages are required: About, Editorial Policy, AI disclosure, Corrections, Contact. Articles show an "Updated" date when edited.

Google Discover (2026-12-12): `pubDate` is the publish time to the minute in UTC, and dates show in IST. A hero is Discover-ready when its 16:9 crop is at least 1200x675 (`images.discover_ready`); Steam lookups prefer such a picture over the 3:1 library art. Publishing writes 16:9, 4:3 and 1:1 crops beside a Discover-ready hero (`images.write_crops`), and the NewsArticle structured data lists them; any other hero is shown on the page while search and social cards use the cover.

After deploy: ping IndexNow (Bing, Yandex), resubmit the sitemap through the Search Console API. Do not use the Google Indexing API for articles.

## 11. Safety layer

- **Kill switch:** repo variable `PAUSED=true` stops all runs.
- **Daily cap:** `DAILY_CAP` (start at 2-4).
- **Circuit breaker:** after `safety.breaker_threshold` (5) consecutive faulted runs, set `PAUSED=true` and open an Issue. A fault is the pipeline itself misbehaving: a crash, bad configuration, a missing writer family, a verifier with no usable verdict. A story the fact checker or the publish gates reject is the checks working, not a fault (owner decision, 2026-12-12, after five rejections of different stories paused publishing for 11 hours): it counts toward the separate `safety.rejection_threshold` (10, about 30 hours of runs with every story failing), which still opens the breaker. A publish clears both counts; the Telegram alert says which count a failure went to.
- **Concurrency:** one publish run at a time.
- **Publish modes** (`PUBLISH_MODE`): `draft` opens a PR per article for human merge; `auto` commits directly when all gates pass. Stay in `draft` until about 50 articles have been reviewed.
- **Alerts:** failed workflows email the owner; optional Telegram message. When a deploy makes an article live, the Announce workflow sends its cover (`sendPhoto`, caption = the live link and the unpublish instructions) and the stage-13 social drafts as copyable blocks; without drafts, or if Telegram refuses the photo, it sends the text message alone.
- Batch commits: one commit per run, so the workflow builds and deploys once per run.

## 12. Workflows

- `publish.yml`: schedule about every 3 hours (schedules can be delayed). Runs the pipeline, commits, then builds and deploys itself with `npm run deploy`, authenticated with the `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` GitHub secrets.
- `announce.yml`: after every successful Deploy on `main`, sends each newly added article to the owner's Telegram (cover, live link, unpublish instructions, and the stage-13 social drafts for posting by hand). It never posts to X or Reddit.
- `site-check.yml`: on every push to `main` and on pull requests. Build, checks, auto-revert on failure.
- Nightly audit (owner-approved 2026-12-20): a cloud scheduled task at 11:30 PM IST runs the `gx-nightly-audit` skill on the day's articles and opens an `Audit: <date>` pull request with wording-only fixes. It merges that pull request itself only when `checks/audit-guard.mjs` passes (existing articles only; no front-matter change except `updatedDate`, `hero.alt`, `hero.credit`; no added number, link or quotation; body at least 200 words) and Site check passes on it; otherwise it leaves it open for the owner.
- `audit-notify.yml`: when an `Audit:` pull request is merged into `main`, sends its body (what was fixed, what was left for the owner, the checks) to the owner's Telegram.
- `weekly.yml`: pulls Search Console and PageSpeed data, writes a short report, updates `data/topic-performance.json`.

## 12a. Evergreen guides (owner-approved 2026-12-20)

Besides the automated news, the owner and Claude write evergreen guides by hand in a session (`.claude/skills/gx-evergreen-guide`): Indian hardware buying guides, PC optimization and error fixes, living explainers. They live in `src/content/articles/` with `format: guide` in the front matter and never pass through the pipeline, so its fact checker does not see them. Instead the session checks every sentence with a number, price, spec or claim against the sources it cites (the promise on the editorial policy page), and the owner approves before the push. Guides follow the same schema, checks and Discover rules as news, including `NewsArticle` JSON-LD, at least two sources and a 1200 px cover. They always carry `updatedDate`, and INR prices carry the date they were checked. Comparison tables are Markdown tables, styled in `src/styles/global.css`. The nightly audit may fix a guide's wording, but `checks/audit-guard.mjs` refuses any change to a line with an INR price, a hardware spec or a table row.

## 13. Hosting limits to respect

Hosting is Cloudflare Workers static assets (not Cloudflare Pages): `npm run deploy` builds the site and runs `wrangler deploy` on `dist/`. The publish workflow does the same build and deploy itself, using the `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` GitHub secrets.

Static assets are limited to 20,000 files per site and 25 MiB per file. Keep images small, use one cover image per article, and check the file count occasionally.

## 14. Tools section

Tools live under `/tools` and run fully in the browser, with data in JSON files in the repo. Each tool page has a title, a short explanation, the tool, and a "how it works" section, with `<SEO />` applied. Build order: mouse sensitivity converter, resolution and frame-time calculator, PSU wattage estimator, storage and download-time calculator. "Can my PC run it" comes later and must say "meets the published requirements", never promise performance. Do not scrape benchmark sites.

## 15. Rollout order

1. Astro skeleton, layout, SEO component, JSON-LD, sitemap, RSS, robots.txt
2. Content collection, article and category pages, sample articles
3. Trust pages, topic hubs, search
4. Quality-gate scripts and tests
5. Site-check workflow
6. Provider function and config
7. Ingest, dedupe, score (review by hand for a few days)
8. Facts sheet, writer, verifier
9. SEO generation and internal links
10. Publish workflow in `draft` mode
11. After about 50 reviewed articles, switch to `auto` at 2-4 per day
12. Weekly report, social posting, tools section

## 16. Ads (future)

- Ads are off until approved. Do not add ad scripts yet.
- Layout includes empty, fixed-size ad slots to avoid layout shift.
- Add a Privacy Policy page now; add a consent banner when ads or tracking cookies go live.
- `public/ads.txt` is added only when an ad account exists.
- Ads never influence what the pipeline publishes or how stories are written.
- Affiliate links are disclosed on the page.

## 17. Non-goals

- No WordPress, no database, no paid SEO tools, no paid backlinks
- No agent frameworks in the pipeline
- No scraping of images or benchmark data from other sites
- No guaranteed rankings; automation controls what we publish, not what Google shows
