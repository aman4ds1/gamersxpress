import { readFileSync } from 'node:fs';
import { readdir, readFile } from 'node:fs/promises';
import { join, relative } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { parse as parseYaml } from 'yaml';

const ARTICLES_DIR = fileURLToPath(new URL('../src/content/articles', import.meta.url));
const HERO_SRC = /^\/images\/[a-z0-9][a-z0-9-]*\.webp$/;
const CONFIG_PATH = fileURLToPath(new URL('../pipeline/config.yaml', import.meta.url));
const BLOCKLIST_PATH = fileURLToPath(new URL('../data/link-blocklist.json', import.meta.url));

// Fallbacks used only when pipeline/config.yaml is unreadable. config.yaml is
// the single source of truth for the content limits, shared with
// pipeline/seo.py and pipeline/gates.py, so this check can never drift.
const DEFAULT_LIMITS = {
  maxTitle: 65,
  minDescription: 70,
  maxDescription: 160,
  minWords: 200,
};

export function loadContentLimits(path = CONFIG_PATH) {
  try {
    const config = parseYaml(readFileSync(path, 'utf8')) ?? {};
    const section = config.content_limits ?? {};
    return {
      maxTitle: section.max_title ?? DEFAULT_LIMITS.maxTitle,
      minDescription: section.min_description ?? DEFAULT_LIMITS.minDescription,
      maxDescription: section.max_description ?? DEFAULT_LIMITS.maxDescription,
      minWords: section.min_words ?? DEFAULT_LIMITS.minWords,
    };
  } catch {
    return { ...DEFAULT_LIMITS };
  }
}

export const LIMITS = loadContentLimits();

const MIN_SOURCES = 2;

// --- internal links ----------------------------------------------------------
// Same rule as pipeline/link.py (bad_internal_link): a /news/ link's text is never a blocked term (a platform, store,
// platform holder or everyday word such as "PC", "Switch", "game"), and at least half of its words appear in the
// target's headline. Links like "game" -> an unrelated story send readers to the wrong page and cost ranking.

const normTerm = (text) => String(text ?? '').toLowerCase().split(/\s+/).filter(Boolean).join(' ');

export function loadLinkBlocklist(path = BLOCKLIST_PATH) {
  const data = JSON.parse(readFileSync(path, 'utf8'));
  return new Set((data.terms ?? []).map(normTerm).filter(Boolean));
}

const LINK_BLOCKLIST = loadLinkBlocklist();
const WORD_RE = /[A-Za-z0-9]+(?:['-][A-Za-z0-9]+)*/g;
const INTERNAL_LINK_RE = /(?<!!)\[([^\]]+)\]\(\/news\/([^)\s#?]+)[^)]*\)/g;

export function badInternalLink(label, targetTitle, blocklist = LINK_BLOCKLIST) {
  const key = normTerm(label);
  if (!key || blocklist.has(key) || blocklist.has(key.replace(/^the /, ''))) return `"${label}" is a blocked link text`;
  if (targetTitle === undefined) return `"${label}" links to a missing article`;
  const wanted = (label.match(WORD_RE) ?? []).map((word) => word.toLowerCase());
  const present = new Set((targetTitle.match(WORD_RE) ?? []).map((word) => word.toLowerCase()));
  const hits = wanted.filter((word) => present.has(word)).length;
  if (wanted.length === 0 || 2 * hits < wanted.length) return `"${label}" is not what "${targetTitle}" is about`;
  return null;
}

export function internalLinkIssues(body, titlesBySlug, blocklist = LINK_BLOCKLIST) {
  const issues = [];
  for (const [, label, slug] of String(body ?? '').matchAll(INTERNAL_LINK_RE)) {
    const reason = badInternalLink(label, titlesBySlug.get(slug.replace(/\/+$/, '')), blocklist);
    if (reason) issues.push(`bad internal link to /news/${slug}: ${reason}`);
  }
  return issues;
}

export function parseArticle(raw, slug) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---\r?\n?([\s\S]*)$/.exec(raw);
  if (!match) return { slug, frontmatter: {}, body: raw, parseErrors: ['missing frontmatter block'] };

  // Parse the front matter with a real YAML parser. A line-based reader only
  // sees the first line of a wrapped scalar, which truncated a valid
  // 113-character description and failed the gate; a real parser reads it whole.
  try {
    const parsed = parseYaml(match[1]);
    const frontmatter = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    return { slug, frontmatter, body: match[2], parseErrors: [] };
  } catch (error) {
    return {
      slug,
      frontmatter: {},
      body: match[2],
      parseErrors: [`invalid frontmatter YAML: ${error.message}`],
    };
  }
}

export function extractHeadings(body) {
  const headings = [];
  let inFence = false;
  for (const line of body.split(/\r?\n/)) {
    if (/^\s*```/.test(line)) {
      inFence = !inFence;
      continue;
    }
    if (inFence) continue;
    const match = /^(#{1,6})\s+(.+?)\s*$/.exec(line);
    if (match) headings.push({ level: match[1].length, text: match[2] });
  }
  return headings;
}

export function countWords(body) {
  const withoutFences = body.replace(/^\s*```[^\n]*\n[\s\S]*?^\s*```/gm, ' ');
  const plain = withoutFences
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/^\s{0,3}#{1,6}\s+/gm, '')
    .replace(/^\s{0,3}>\s?/gm, '')
    .replace(/^\s*[-*+]\s+/gm, '')
    .replace(/^\s*\d+\.\s+/gm, '')
    .replace(/\*\*|__|~~|`/g, '');
  const words = plain.split(/\s+/).filter((word) => word.length > 0);
  return words.length;
}

export function checkArticle(article) {
  const issues = [];
  const { frontmatter, body, slug, parseErrors = [] } = article;
  for (const error of parseErrors) issues.push(error);

  const { maxTitle, minDescription, maxDescription, minWords } = LIMITS;

  const title = typeof frontmatter.title === 'string' ? frontmatter.title : '';
  if (title.trim() === '') issues.push('missing title');
  else if (title.length > maxTitle) issues.push(`title is ${title.length} characters (max ${maxTitle})`);

  const description = typeof frontmatter.description === 'string' ? frontmatter.description : '';
  if (description.trim() === '') issues.push('missing description');
  else if (description.length < minDescription || description.length > maxDescription) {
    issues.push(`description is ${description.length} characters (must be ${minDescription}-${maxDescription})`);
  }

  const sources = Array.isArray(frontmatter.sources) ? frontmatter.sources : [];
  if (sources.length < MIN_SOURCES) issues.push(`has ${sources.length} source(s) (min ${MIN_SOURCES})`);

  if (typeof frontmatter.image === 'string' && frontmatter.image.trim() !== '') {
    const imageAlt = typeof frontmatter.imageAlt === 'string' ? frontmatter.imageAlt.trim() : '';
    if (imageAlt === '') issues.push('image is set without imageAlt');
  }

  if (frontmatter.hero !== undefined && frontmatter.hero !== null) {
    const hero = frontmatter.hero;
    if (typeof hero !== 'object' || Array.isArray(hero)) {
      issues.push('hero must be an object with src, alt, credit and license');
    } else {
      for (const key of ['src', 'alt', 'credit', 'license']) {
        if (typeof hero[key] !== 'string' || hero[key].trim() === '') issues.push(`hero.${key} is missing`);
      }
      if (typeof hero.src === 'string' && hero.src !== '' && !HERO_SRC.test(hero.src)) {
        issues.push(`hero.src must be a local /images/<name>.webp file, not ${hero.src}`);
      }
      if (hero.title !== undefined && (typeof hero.title !== 'string' || hero.title.length > 200)) {
        issues.push('hero.title must be a string of at most 200 characters');
      }
      for (const key of ['licenseUrl', 'sourceUrl']) {
        if (hero[key] !== undefined && !(typeof hero[key] === 'string' && hero[key].startsWith('https://'))) {
          issues.push(`hero.${key} must be an https link`);
        }
      }
    }
  }

  const words = countWords(body);
  if (words < minWords) issues.push(`body has ${words} words (min ${minWords})`);

  const headings = extractHeadings(body);
  const h1Count = headings.filter((heading) => heading.level === 1).length;
  if (h1Count > 1) issues.push(`body has ${h1Count} H1 headings (max 1)`);

  let previous = 1;
  for (const heading of headings) {
    if (heading.level > previous + 1) {
      issues.push(
        `heading levels skip: h${previous} -> h${heading.level} at "${heading.text}"`,
      );
      break;
    }
    previous = heading.level;
  }

  return { slug, title, descLength: description.length, words, sources: sources.length, h1Count, headings: headings.length, issues };
}

// `published`: articles a link may also point to but which are not checked (the pipeline checks one draft on its own).
export function checkArticles(articles, published = []) {
  const results = articles.map((article) => checkArticle(article));
  const titlesBySlug = new Map(
    [...published, ...articles].map((article) => [article.slug, typeof article.frontmatter?.title === 'string' ? article.frontmatter.title : '']),
  );
  articles.forEach((article, index) => results[index].issues.push(...internalLinkIssues(article.body, titlesBySlug)));
  const bySlug = new Map();
  const byTitle = new Map();
  for (const result of results) {
    const slugKey = result.slug.toLowerCase();
    if (bySlug.has(slugKey)) {
      const other = bySlug.get(slugKey);
      result.issues.push(`duplicate slug with ${other.slug}`);
      other.issues.push(`duplicate slug with ${result.slug}`);
    } else {
      bySlug.set(slugKey, result);
    }
    const titleKey = result.title.trim().toLowerCase();
    if (titleKey !== '' && byTitle.has(titleKey)) {
      const other = byTitle.get(titleKey);
      result.issues.push(`duplicate title with ${other.slug}`);
      other.issues.push(`duplicate title with ${result.slug}`);
    } else if (titleKey !== '') {
      byTitle.set(titleKey, result);
    }
  }
  return results;
}

function printTable(results) {
  const columns = [
    ['Article', (r) => r.slug],
    ['Title', (r) => String(r.title.length)],
    ['Desc', (r) => String(r.descLength)],
    ['Sources', (r) => String(r.sources)],
    ['Words', (r) => String(r.words)],
    ['H1', (r) => String(r.h1Count)],
    ['Headings', (r) => String(r.headings)],
    ['Status', (r) => (r.issues.length === 0 ? 'pass' : 'FAIL')],
  ];
  const rows = results.map((result) => columns.map(([, get]) => get(result)));
  const widths = columns.map(([name], index) =>
    Math.max(name.length, ...rows.map((row) => row[index].length)),
  );
  const line = (cells) => cells.map((cell, index) => cell.padEnd(widths[index])).join('  ');
  console.log(line(columns.map(([name]) => name)));
  console.log(line(widths.map((width) => '-'.repeat(width))));
  for (const row of rows) console.log(line(row));
}

async function readArticles(articlesDir, files) {
  const articles = [];
  for (const file of files) {
    const raw = await readFile(join(articlesDir, file), 'utf8');
    articles.push(parseArticle(raw, file.replace(/\.md$/, '')));
  }
  return articles;
}

export async function run(articlesDir = ARTICLES_DIR, publishedDir = null) {
  const files = (await readdir(articlesDir)).filter((name) => name.endsWith('.md')).sort();
  if (files.length === 0) {
    console.log('check-articles: no articles in src/content/articles/ — nothing to check');
    return;
  }
  const articles = await readArticles(articlesDir, files);
  const published = publishedDir
    ? await readArticles(publishedDir, (await readdir(publishedDir)).filter((name) => name.endsWith('.md')))
    : [];

  const results = checkArticles(articles, published);
  const failures = results.filter((result) => result.issues.length > 0);

  console.log(`check-articles: ${results.length} article(s) in ${relative(process.cwd(), articlesDir).replaceAll('\\', '/')}\n`);
  printTable(results);

  if (failures.length > 0) {
    console.log('');
    for (const result of failures) {
      for (const issue of result.issues) console.log(`✗ ${result.slug}: ${issue}`);
    }
    console.log(`\ncheck-articles: ${failures.length} of ${results.length} article(s) failed`);
    process.exitCode = 1;
    return;
  }
  console.log(`\ncheck-articles: all ${results.length} article(s) passed`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  await run();
}
