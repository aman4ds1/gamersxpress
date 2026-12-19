---
name: gx-article-pipeline
description: Change or debug the GamersXpress article pipeline (pipeline/*.py, prompts/*.md) — writer prompts, verifier, publish gates, gate repair, lengthen pass, circuit breaker, image sourcing, internal links. Use before editing any of those.
---

# GamersXpress article pipeline

1. **Read `docs/PLAN.md` first.** It is the spec. If the task conflicts with it, say so; do not improvise.
2. **Scope.** Keep pipeline changes (`pipeline/`, `prompts/`, `data/`) separate from Astro template edits (`src/`) unless the task needs both.
3. **Facts.** Every claim stays sourced and verified. Never let a prompt state a rumor as fact. A draft that fails verification or the gates is rejected, not softened past the checks.
4. **Length.** The lengthen pass (`prompts/writer-lengthen.md`, `write.validate_lengthen`) may only add sentences with facts the draft left out, up to the word floor + 60. It must not edit, move or remove sentences, add headings or touch front matter. Do not loosen that to "make articles deeper"; depth comes from the writer prompt and sources.
5. **Breaker.** Faults (crash, bad config, no verifier verdict) count toward `safety.breaker_threshold`; rejections by the fact checker or gates count toward `safety.rejection_threshold`. A publish clears both. Keep them separate (PLAN.md, safety section).
6. **Images.** Commons photos must be real photos at least 1200 px wide (`pipeline/commons.py`), not logos, renders or box shots. Reject a low-res or mismatched image before publish — this applies to every cron run, not only Telegram `/blog` topics.
7. **Internal links.** Never link platforms, stores or generic words (`data/link-blocklist.json`, enforced in `pipeline/link.py` and `checks/check-articles.mjs`). Never link to an empty category.
8. **Verify before finishing:**
   - `python -m pytest -q` (from the repo root)
   - `python -m pipeline.run --dry-run --dry-run-scenario pass` (also `fail-verify` and `fail-gate` when touching verify or gates) — runs on sample data, never touches `src/` or real `data/`.
   - Add a regression test or fixture (`pipeline/fixtures/`) for each bug fixed.
   - If articles or `src/` changed: `npm run build` and `npm run check`.
9. Never commit or push without asking.
