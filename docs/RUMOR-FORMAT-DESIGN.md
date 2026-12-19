# Design: a labelled "Rumor" article format

Status: **proposal, nothing implemented.** Written 22 November 2026 for the owner to approve or change.
PLAN.md must be updated first, because this adds a new outcome to stage 6 (confirmation).

## 1. Why

- Rumor and leak stories draw readers, and the big outlets run them (IGN family, Kotaku, Dexerto, PC Gamer, VGC).
- Today the pipeline writes none: a rumor never confirms a story (`evidence_confirmation`, `run._READY_CLAIM_KINDS`).
- The project rule is "never state rumors as fact; sources are always cited". It does not forbid covering a rumor
  as a rumor. This design does that, labelled and attributed.

## 2. How other outlets do it (read from 7 live articles, 22 Nov 2026; not a full survey)

1. The hedge is in the headline: "reportedly", "claims", "rumoured to be", "said to be".
2. The first sentence repeats the hedge and names who reported it.
3. They name the reporting outlet or a primary document ("According to a report in The Ankler", "a WARN notice").
4. They say what is not confirmed ("has yet to announce...").
5. They update the article when the status changes (Eurogamer's "UPDATE: a WARN notice confirms 37 layoffs").
6. Few boilerplate "grain of salt" lines. Not checked: page labels, tags or categories (only article text was read).

## 3. What already exists (checked in the code)

| Piece | Where | Relevance |
|---|---|---|
| Claim kind `rumor` | `facts.py`, `write.py` (rank), `run.py` | Rumor claims never count toward readiness or confirmation. |
| Relayed-report draft | `facts.single_origin_drafts: true`, `facts._single_origin`, `write.single_origin_note`, `publish.effective_mode` | One named origin reported by 2+ owners becomes a labelled `verification: single-origin` draft, never auto-published. Kinds `confirmed`, `statement`, `reported` only. |
| Rumor-as-fact check | `verify.py` (`rumors_stated_as_fact`), `run.py` deletes flagged sentences | Would delete the very sentences a rumor article is about. |
| Rumor-in-title ban | `seo.py` lines ~868-873 | A rumor value must not appear in title or description. **Direct conflict.** |
| Hedge-drop check | `facts.rumor_hedge_words` | Demotes a claim to rumor when its source hedge is dropped. Reusable as a guard. |
| Blocked-topic filter | `score.load_blocked_topics`, `cluster.cluster_blocked_topic` | Reusable to keep out stories about private persons. |
| Daily cap | `safety.daily_cap: 4` | Caps all publishing. |
| Schema | `src/content.config.ts`: `verification: z.enum(['single-origin'])` | Needs a second value. |

## 4. Proposed behaviour

**4.1 Eligibility ("rumor candidate").** A story that stage 6 leaves `unconfirmed`, where:
- the central fact is kind `rumor` or `reported` (never `opinion`);
- one named origin (person, organization or outlet; never anonymous, never "sources familiar") is verified
  (quote found, speaker grounded) in at least `rumor.min_owners` independent owners' articles (default 2);
- every article the story rests on comes from an allow-listed outlet (owner decision 1: established outlets such as IGN and
  Kotaku; the origin they name may be anyone named, but must be named);
- no blocked-topic match (4.5).
It is a new `rule: "rumor"` beside `tier1`, `first-party`, `two-independent-origins`, `single-origin`.
Stories that qualify for a stronger rule keep it. This reuses `_single_origin` with the kind filter widened.

**4.2 Writer.** A rumor note, like `single_origin_note`, added to the facts view only for these stories:
- the headline contains a hedge word from `rumor.hedge_words` (reportedly, rumored, claims, leak, said to...);
- the first sentence names the origin and carries the hedge;
- every claim sentence names its origin in the same sentence;
- never "confirmed", never the publication's own voice;
- one fixed closing sentence added in code, not by the model: "GamersXpress has not independently confirmed this report."
  A company-specific "has not confirmed" line is added only when a sheet claim says so.

**4.3 Checks (all in code, no new model call).**
- Headline, description and first sentence must contain an allowed hedge word (new gate; reuses `rumor_hedge_words` logic).
- `seo.validate`: the rumor-in-title ban is skipped only for `rule: "rumor"` and only when the hedge check passes.
- Verifier: for `rule: "rumor"`, `rumors_stated_as_fact` is judged against attribution ("X reports that...") instead of
  deleting the sentence; every other check (grounding, numbers, dates, relative time, names) is unchanged.
- `run.py` does not delete rumor-claim sentences for this rule.

**4.4 Label and page.**
- Front matter `verification: rumor` (schema enum becomes `['single-origin', 'rumor']`).
- Layout shows a visible "Rumor" badge on the article page and the card. Layout and JSON-LD stay generated in code.
  Whether to mark it up differently for Google is open (section 7, decision 5; not verified).

**4.5 Out of scope: stories about private individuals.** A blocked-topic group applied only to this format:
arrests, charges, lawsuits, affairs, sexual misconduct, assault, death, health, "allegedly told/said". It is keyword-based and
will miss some, so phase 1 relies on human review. Business rumors (layoffs, delays, pricing, leaks about games and hardware) are in scope.

**4.6 Publishing.**
- Phase 1: always a draft (pull request) via the existing `effective_mode`; the owner reads each one.
- Phase 2, after the owner has reviewed enough: `rumor.mode: auto` with `rumor.daily_cap` (suggest 1), counted inside `safety.daily_cap`.

**4.7 Updates.** Not automated. A published rumor can go stale. Phase 1: the owner updates or removes it.
Later option: when a later run confirms the same cluster, flag the earlier article for an update (needs its own design).

## 5. Config sketch (`pipeline/config.yaml`, off by default)

```yaml
rumor:
  enabled: false
  min_owners: 2
  allowed_outlets: []        # owner-approved outlets whose articles may be relied on; empty = none allowed
  allow_anonymous_sources: false   # owner decision 2: no
  hedge_words: [reportedly, rumored, rumoured, claims, leak, said to, allegedly, could]
  blocked_topics: [...]      # section 4.5
  mode: draft                # draft | auto
  daily_cap: 1
```

## 6. Impact

- **Files touched:** `facts.py` (rule, kind filter), `write.py` (note, fixed sentence), `verify.py` (attribution check for the rule),
  `run.py` (skip rumor-sentence deletion for the rule), `seo.py` (conditional exception), `gates.py` (hedge gate),
  `publish.py` (label, mode), `config.yaml`, `src/content.config.ts`, article layout and card, PLAN.md, tests.
- **Unchanged:** every story that confirms by a current rule, the tier system, feeds, images, the daily cap logic for other stories.
- **Rollback:** `rumor.enabled: false` restores today's behaviour; existing rumor articles keep their label.
- **Cost:** no new model calls expected (it reuses the grouping and verifier calls of the story). Not measured.
- **Expected volume (measured 23 Nov 2026 on the 64 saved unconfirmed stories; an upper bound, because it looked for a
  verified named speaker anywhere in a story, not only on the central fact):**
  central claim kinds: 28 confirmed, 26 reported, 8 statement, 1 rumor, 1 opinion (only 20 of about 1,200 claims are kind `rumor`);
  26 stories have any verified named speaker; 10 have one in 2+ owners' articles; 4 have one in 2+ owners from the suggested
  allow-list (IGN family, Kotaku, Polygon, VGC, PC Gamer). Those 4 are named people's statements (Epic, Creative Assembly,
  Valve, Rebel Wolves), not rumors. So at most about 6% of this pool would qualify, and few of those are rumors.
  The limit is the evidence check: most stories have no verified named speaker (reasons seen: "quote missing", "quote not found",
  "no named speaker", "no attribution cue"). Why it fails so often has not been investigated.

## 7. Decisions for the owner (23 November 2026)

1. **Decided:** only established outlets may be relied on (allow-list). Suggested start, from feeds already configured: IGN,
   Eurogamer, Rock Paper Shotgun (one owner), Kotaku, Polygon, VGC, PC Gamer. Owner to confirm or trim the list.
2. **Decided:** no anonymous sources ("people familiar with the matter", "sources say"). A named outlet or person is required.
3. **Decided:** two independent owners (`rumor.min_owners: 2`). Outlets with one owner count once (IGN, Eurogamer, Rock Paper Shotgun).
4. **Decided:** badge wording "Unconfirmed report".
5. **Checked online:** see section 10.

## 10. Google check (23 November 2026)

Primary pages were read by a helper agent (not by me directly): Google News policies and Google Search spam policies.
- **No rule on rumors.** The News policies page has no text on rumors, speculation, unconfirmed or "reported" claims,
  and no article-type labels. It has nothing on AI or automatically generated content.
- **Misleading content (News):** previews must not promise details the article does not contain. So the hedged headline
  and description must match the body.
- **Transparency (News):** clear dates and bylines; information about the authors, publication and publisher; information
  about the company or network behind the content; contact information. Not yet checked against our site.
- **Spam policies:** scaled content abuse means many pages made mainly to manipulate rankings, "no matter how it's created".
  Examples include scraping or republishing other sites' content "without adding any original content or value, or even
  citing the original source", and stitching content from different pages "without adding value".
  So a bare rewrite of another outlet's scoop is the risky shape; attributed coverage with added context is the safe shape.
- **Secondary source (not Google's page):** Google's publisher (ads) policy on unreliable claims says it looks at whether a
  false claim is stated as fact or reported/discussed as a claim. That policy is about elections, health and crises.
- Not found: any statement on traffic or ranking effects of labelled rumors. Absence of a rule is not approval; policies change.
  Ads are off (`ADS_ENABLED=false`), so ad-policy rules do not apply yet.

## 8. Risks

| Risk | Mitigation | Still open |
|---|---|---|
| A hedge dropped, rumor read as fact | Code gates on title, description and first sentence; existing hedge-drop check | Prose in the body is checked by the verifier only |
| Wrong rumor published | Draft-only in phase 1; allow-list; 2 owners | A confirmed-false rumor stays until the owner removes it |
| Story about a private person | Blocked-topic group; human review | Keyword filter is imperfect |
| Rumor share grows too large | `rumor.daily_cap`; counted in `safety.daily_cap` | Right share is a judgement |
| Thin duplicate of another outlet's scoop | Require the fixed attribution and the context sentences from the sheet | Originality is not measured |

## 9. Rollout

1. Measure: run the proposed eligibility rule over saved sheets and fresh runs without writing; report how many stories qualify and read them.
2. Implement behind `rumor.enabled: false` with tests; update PLAN.md.
3. Enable in draft mode; the owner reviews the first 10.
4. Decide on `mode: auto` and the cap from those 10.
