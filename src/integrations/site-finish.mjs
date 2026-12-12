/**
 * Post-build finish for the static output (no dependencies, runs in astro:build:done).
 *
 * 1. Internal page links get their trailing slash. Pages are served as /path/ (canonical, sitemap and RSS all
 *    use it); Cloudflare answers /path with a 307 to /path/, so a link without the slash cost every click and
 *    every crawl a redirect (Ahrefs site audit, 2026-12-12). Fixing it here covers components, Markdown bodies
 *    and the pipeline's links in one place.
 * 2. Pages marked noindex are dropped from the sitemap, so the sitemap only lists pages meant to be indexed.
 *
 * Must come after sitemap() in the integrations list.
 */
import { readdir, readFile, writeFile } from 'node:fs/promises';
import { join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

/** Adds the slash to a root-relative page link: /about#x -> /about/#x. Files (a dot in the last segment), the
 * root, protocol-relative links and links that already end in a slash are left alone. */
export function withSlash(href) {
  if (!href.startsWith('/') || href.startsWith('//')) return href;
  const cut = href.search(/[?#]/);
  const path = cut === -1 ? href : href.slice(0, cut);
  const rest = cut === -1 ? '' : href.slice(cut);
  if (path.endsWith('/')) return href;
  const last = path.slice(path.lastIndexOf('/') + 1);
  if (last.includes('.')) return href;
  return `${path}/${rest}`;
}

export function fixLinks(html) {
  return html.replace(/(<a\b[^>]*?\shref=")(\/[^"]*)"/g, (_, start, href) => `${start}${withSlash(href)}"`);
}

async function htmlFiles(dir) {
  const out = [];
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) out.push(...(await htmlFiles(path)));
    else if (entry.name.endsWith('.html')) out.push(path);
  }
  return out;
}

export default function siteFinish() {
  return {
    name: 'site-finish',
    hooks: {
      'astro:build:done': async ({ dir, logger }) => {
        const root = fileURLToPath(dir);
        const noindex = new Set();
        let changed = 0;
        for (const file of await htmlFiles(root)) {
          const html = await readFile(file, 'utf8');
          const fixed = fixLinks(html);
          if (fixed !== html) {
            await writeFile(file, fixed);
            changed += 1;
          }
          if (/<meta name="robots" content="[^"]*noindex/.test(html)) {
            const rel = relative(root, file).split(sep).join('/');
            noindex.add(`/${rel.replace(/(^|\/)index\.html$/, '$1')}`);
          }
        }
        logger.info(`trailing slash added to links in ${changed} page(s)`);

        for (const name of await readdir(root)) {
          if (!/^sitemap-\d+\.xml$/.test(name)) continue;
          const file = join(root, name);
          const xml = await readFile(file, 'utf8');
          const kept = xml.replace(/<url>\s*<loc>([^<]*)<\/loc>[\s\S]*?<\/url>/g, (entry, loc) =>
            noindex.has(new URL(loc).pathname) ? '' : entry,
          );
          if (kept !== xml) {
            await writeFile(file, kept);
            logger.info(`${name}: dropped noindex pages`);
          }
        }
      },
    },
  };
}
