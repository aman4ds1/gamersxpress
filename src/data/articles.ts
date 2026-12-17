import { getCollection } from 'astro:content';
import type { CollectionEntry } from 'astro:content';
import { PLATFORM_TOPICS, type Category } from './categories';
import { entitySlug } from './entities';

export type Article = CollectionEntry<'articles'>;

/** Every published article, newest first, each one once. */
export async function sortedArticles(): Promise<Article[]> {
  const seen = new Set<string>();
  return (await getCollection('articles'))
    .sort((a, b) => b.data.pubDate.valueOf() - a.data.pubDate.valueOf())
    .filter((article) => !seen.has(article.id) && Boolean(seen.add(article.id)));
}

/** Minutes to read an article's body at 220 words a minute (at least 1). Counted from the Markdown at build time. */
export function readingMinutes(body: string | undefined): number {
  const words = (body ?? '')
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .split(/\s+/)
    .filter((word) => /[\p{L}\p{N}]/u.test(word)).length;
  return Math.max(1, Math.ceil(words / 220));
}

/** One date style everywhere: "Nov 20, 2026". */
export const formatDate = (date: Date) =>
  date.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'Asia/Kolkata' });

/** An article's own date with its time, as news sites show it: "Dec 17, 2026, 5:38 AM IST" (same zone as formatDate). */
export const formatDateTime = (date: Date) =>
  `${formatDate(date)}, ${date.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', timeZone: 'Asia/Kolkata' })} IST`;

/**
 * An article's rendered HTML split after its `after`-th top-level paragraph, so a "Related" box can sit inside the
 * story (as news sites place one) without a script or a layout jump. Paragraphs inside lists, quotes or tables do
 * not count. Returns null when the story is too short to have text on both sides (fewer than after + 2 paragraphs).
 */
export function splitAfterParagraph(html: string, after = 3): [string, string] | null {
  const depthTags = ['blockquote', 'li', 'table', 'figure', 'aside'];
  const closes = [...html.matchAll(/<\/p>/g)].map((match) => match.index! + match[0].length);
  const topLevel = closes.filter((end) => {
    const before = html.slice(0, end);
    return depthTags.every(
      (tag) => (before.match(new RegExp(`<${tag}[\\s>]`, 'g')) ?? []).length === (before.match(new RegExp(`</${tag}>`, 'g')) ?? []).length,
    );
  });
  if (topLevel.length < after + 2) return null;
  const cut = topLevel[after - 1];
  return [html.slice(0, cut), html.slice(cut)];
}

export interface CardImage {
  src: string;
  width: number;
  height: number;
  /** A portrait or square picture is shown whole instead of cropped. */
  tall: boolean;
}

/** The fallback pictures in public/images/default-<category>.webp are all 1200x675. */
const DEFAULT_SIZE = { width: 1200, height: 675 };

/** The picture for a card: the article's own hero image, or the default picture for its category. */
export function cardImage(article: Article): CardImage {
  const hero = article.data.hero;
  if (hero) return { src: hero.src, width: hero.width, height: hero.height, tall: hero.width / hero.height < 1.2 };
  const category: Category = article.data.category;
  return { src: `/images/default-${category}.webp`, ...DEFAULT_SIZE, tall: false };
}

export interface TopicCount {
  entity: string;
  slug: string;
  count: number;
  /** The articles about this topic, newest first. */
  articles: Article[];
}

/** Topics (entities that have a topic page) ranked by how many articles cover them, then by name. */
export function topicCounts(articles: Article[]): TopicCount[] {
  // Grouped by slug, exactly like the topic pages (src/pages/topic/[entity].astro), so a count matches its page.
  const bySlug = new Map<string, TopicCount>();
  for (const article of articles) {
    const slugs = new Map(article.data.entities.map((entity) => [entitySlug(entity), entity]));
    for (const [slug, entity] of slugs) {
      if (!slug) continue;
      const entry = bySlug.get(slug);
      if (entry) {
        entry.count += 1;
        entry.articles.push(article);
      } else bySlug.set(slug, { entity, slug, count: 1, articles: [article] });
    }
  }
  return [...bySlug.values()].sort((a, b) => b.count - a.count || a.entity.localeCompare(b.entity));
}

/**
 * One picture per topic for a list of topics, each from a different article where possible: the newest article of
 * the topic that has its own picture, was not used by an earlier topic and, when one does, names the topic in its
 * title. `articles` of each topic are newest first.
 */
export function distinctThumbnails(topics: TopicCount[]): CardImage[] {
  const used = new Set<string>();
  return topics.map(({ entity, articles }) => {
    // A story whose title names the topic first: the Zelda story mentions Sony, but its picture is not Sony's.
    const named = (article: Article) => article.data.title.toLowerCase().includes(entity.toLowerCase());
    const pick =
      articles.find((article) => named(article) && article.data.hero && !used.has(article.id)) ??
      articles.find((article) => article.data.hero && !used.has(article.id)) ??
      articles.find((article) => !used.has(article.id)) ??
      articles[0];
    used.add(pick.id);
    return cardImage(pick);
  });
}

/**
 * Up to `n` other articles related to `article`: 3 points per shared entity, 2 per shared tag, 1 for the same
 * category; ties go to the newer one. When fewer than `n` share anything, the newest articles fill the list.
 * `articles` must be sorted newest first.
 */
export function relatedArticles(article: Article, articles: Article[], n = 3): Article[] {
  const lower = (values: string[]) => new Set(values.map((value) => value.toLowerCase()));
  const entities = lower(article.data.entities);
  const tags = lower(article.data.tags);
  const others = articles.filter((other) => other.id !== article.id);
  const scored = others
    .map((other, index) => {
      let score = other.data.category === article.data.category ? 1 : 0;
      for (const entity of lower(other.data.entities)) if (entities.has(entity)) score += 3;
      for (const tag of lower(other.data.tags)) if (tags.has(tag)) score += 2;
      return { other, score, index };
    })
    .filter(({ score }) => score > 0)
    .sort((a, b) => b.score - a.score || a.index - b.index)
    .map(({ other }) => other);
  const picked = scored.slice(0, n);
  for (const other of others) {
    if (picked.length >= n) break;
    if (!picked.includes(other)) picked.push(other);
  }
  return picked;
}

const platformSlugs = new Map(
  Object.entries(PLATFORM_TOPICS).map(([category, names]) => [category, new Set(names.map(entitySlug))]),
);
/** Slugs of every platform topic: they have nav pages, so "Most covered" leaves them out. */
export const PLATFORM_SLUGS = new Set([...platformSlugs.values()].flatMap((slugs) => [...slugs]));

/** True when `article` belongs on `category`'s page: filed under it, or about one of its platforms. */
export function inCategory(article: Article, category: Category): boolean {
  if (article.data.category === category) return true;
  const slugs = platformSlugs.get(category);
  return Boolean(slugs && article.data.entities.some((entity) => slugs.has(entitySlug(entity))));
}
