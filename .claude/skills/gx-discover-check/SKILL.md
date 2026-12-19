---
name: gx-discover-check
description: Check GamersXpress pages and templates for SEO and Google Discover readiness (robots, JSON-LD, author, images, internal links). Use after editing layouts, article templates or SEO code, or when asked to audit the site's SEO/Discover.
---

# GamersXpress SEO / Discover check

SEO is generated in code (`src/layouts/BaseLayout.astro`, JSON-LD, sitemap). A model never writes HTML meta tags.

1. Run `npm run build`, then `npm run check:seo` (checks the built `dist/`) and `npm run check`.
2. `check:seo` does not test the items below; confirm them in the built HTML (`dist/`) and the source:
   - `<meta name="robots" content="max-image-preview:large">` on indexable pages (`noindex` only where intended).
   - JSON-LD: `NewsArticle` with `datePublished`, `dateModified`, `author`, `image`; `BreadcrumbList`; `Person` for the named author (Aman Verma) with a `ProfilePage`; `Organization` and `WebSite`.
   - Canonical URLs use `https://gamersxpress.com`.
   - Cover images are at least 1200 px wide.
   - Internal links obey `data/link-blocklist.json` and never point to empty categories.
   - GA4 loads only after consent (Consent Mode defaults to denied); no ad scripts.
3. Report each item as **Critical**, **Warning** or **Passed**, with the file path and line.
4. Fix only what the task asks; list other findings for the owner.
