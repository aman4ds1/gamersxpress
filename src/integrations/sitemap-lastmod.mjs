/**
 * <lastmod> for the sitemap (@astrojs/sitemap's `serialize` option): the date each page's content last changed.
 *
 * - An article: its updatedDate, else its pubDate.
 * - A listing (home, /news, a category, a topic, the author page): the newest of the articles it lists, using the
 *   same rules as the pages themselves (src/data/articles.ts inCategory, src/pages/topic/[entity].astro).
 * - Any other page (about, privacy...): no lastmod. Google only trusts a lastmod that is accurate, and those pages
 *   have no dated history, so none is given rather than a made-up one.
 *
 * Reads the Markdown front matter directly because astro.config cannot use astro:content.
 */
import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse as parseYaml } from 'yaml';
import { PLATFORM_TOPICS } from '../data/categories.ts';
import { entitySlug } from '../data/entities.ts';

const ARTICLES_DIR = fileURLToPath(new URL('../content/articles', import.meta.url));

function loadArticles(dir = ARTICLES_DIR) {
  const articles = [];
  for (const name of readdirSync(dir)) {
    if (!name.endsWith('.md')) continue;
    const match = /^---\r?\n([\s\S]*?)\r?\n---/.exec(readFileSync(join(dir, name), 'utf8'));
    if (!match) continue;
    const data = parseYaml(match[1]) ?? {};
    const modified = new Date(data.updatedDate ?? data.pubDate);
    if (Number.isNaN(modified.valueOf())) continue;
    articles.push({
      slug: name.replace(/\.md$/, ''),
      category: String(data.category ?? ''),
      entitySlugs: new Set((data.entities ?? []).map((entity) => entitySlug(String(entity))).filter(Boolean)),
      modified,
    });
  }
  return articles;
}

const newest = (articles) =>
  articles.reduce((latest, article) => (!latest || article.modified > latest ? article.modified : latest), undefined);

/** A function from a page's pathname ("/news/x/") to its lastmod Date, or undefined. */
export function lastmodResolver(articles = loadArticles()) {
  const platformSlugs = new Map(
    Object.entries(PLATFORM_TOPICS).map(([category, topics]) => [category, new Set(topics.map(entitySlug))]),
  );
  const inCategory = (article, category) =>
    article.category === category ||
    [...(platformSlugs.get(category) ?? [])].some((slug) => article.entitySlugs.has(slug));
  const bySlug = new Map(articles.map((article) => [article.slug, article]));

  return (pathname) => {
    const parts = pathname.split('/').filter(Boolean);
    if (parts.length === 0 || (parts.length === 1 && ['news', 'author'].includes(parts[0]))) return newest(articles);
    const [section, key] = parts;
    if (section === 'news') return bySlug.get(key)?.modified;
    if (section === 'author') return newest(articles);
    if (section === 'category') return newest(articles.filter((article) => inCategory(article, key)));
    if (section === 'topic') return newest(articles.filter((article) => article.entitySlugs.has(key)));
    return undefined;
  };
}

/** The `serialize` hook: adds lastmod where the page has an accurate one. */
export function withLastmod() {
  const resolve = lastmodResolver();
  return (item) => {
    const lastmod = resolve(new URL(item.url).pathname);
    return lastmod ? { ...item, lastmod: lastmod.toISOString() } : item;
  };
}
