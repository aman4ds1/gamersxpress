# GamersXpress project rules

> **Review gate.** At the start of every session, before starting any new task,
> check for `docs/REVIEW-PENDING.md`. If it exists, open it and tell the user —
> in a few lines — that there are changes waiting to be reviewed, then wait for
> their go-ahead before doing anything else. Do not start new work while that
> file is present.

- Stack: Astro (static output), TypeScript, Tailwind. No database, no server code, no SSR.
  - Exception (owner-approved, 2026-11-12): `workers/pipeline-trigger/` is a Cloudflare Worker that only starts the Pipeline workflow on a cron schedule, because GitHub's own schedule skips most runs. It serves no pages and handles no site requests, so the site itself still has no server code.
  - Exception (owner-requested, 2026-11-19): `workers/telegram-topic/` is a second Cloudflare Worker that receives the owner's Telegram messages (`/blog <topic> | <idea> | <urls>`) and only starts the Pipeline workflow with that topic as input. It accepts calls only with Telegram's secret header and only from the owner's chat, serves no pages, stores nothing, and cannot write or publish; the article still passes the normal fact, verifier and gate checks.
  - Extension (owner-requested, 2026-11-29): the same Worker also handles `/reset` and the "Reset breaker" button on the pipeline's breaker alerts, from the owner's chat only, by starting the Pipeline workflow with its existing `reset_breaker` input. It changes no state itself.
- Site URL: https://gamersxpress.com. Keep `site` in astro.config set to it.
- Articles are Markdown in src/content/articles/ and must match the Zod schema.
- Never commit secrets. API keys come from environment variables only; keep .env gitignored.
- Do not add ad scripts, analytics cookies, or tracking. Ad slots stay behind ADS_ENABLED=false until the owner turns them on.
  - Exception (owner-approved, 2026-11-11; changed from Tag Manager to a direct tag on 2026-11-12): Google Analytics 4, measurement ID G-NC7DCQ7KT1, is loaded directly with gtag.js. Analytics cookies are set only after a visitor accepts the consent banner (src/components/ConsentBanner.astro). Consent Mode defaults to denied in src/layouts/BaseLayout.astro. Do not load Google tags or set analytics cookies without that consent. Ad scripts remain forbidden.
- After every change: run `npm run build` and `npm run check`, and fix errors before finishing.
- Hosting is Cloudflare Workers static assets (not Pages). Deploy with `npm run deploy` (builds the site, then `wrangler deploy` of `dist/`). The publish workflow must build and deploy itself using the `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` GitHub secrets.
- Keep changes small: one task per session, no unrelated refactors.
- Do not add dependencies without saying why. Prefer built-in Astro features.
- SEO is generated in code (layout, JSON-LD, sitemap). Never let a model write HTML meta tags directly.
  - Keep these Discover invariants: robots `max-image-preview:large` on indexable pages; JSON-LD `NewsArticle` (with `datePublished`, `dateModified`, `author`, `image`), `BreadcrumbList`, and `Person` for the named author; cover images (`og:image` and the first JSON-LD image) at least 1200 px wide, other JSON-LD crops at least 50,000 pixels; internal links obey `data/link-blocklist.json` and never point to empty categories. `npm run check:seo` (after a build) enforces all of these except the link rules, which `npm run check` covers (skill: `gx-discover-check`).
- Pipeline work: use the `gx-article-pipeline` skill. Test Python changes with `python -m pytest -q` and `python -m pipeline.run --dry-run` before anything goes live.
- Tools under /tools run entirely in the browser. No server calls.
- Never state rumors as fact in article-generation prompts; sources are always cited.
- For any Astro config, content collection, routing, or integration question, look it up in the Astro docs via the MCP before writing code. Don't rely on memory for Astro APIs.
- Read docs/PLAN.md before pipeline work and follow it. If a task conflicts with it, say so instead of improvising.
- Never delete or modify files outside the repository, and never delete any file that was not named in the prompt. If something should be removed, list it and wait for confirmation.
