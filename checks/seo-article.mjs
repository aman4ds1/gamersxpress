// Discover checks for built pages (AGENTS.md: Discover invariants).
// Pure helpers so seo-dist.mjs can run them and tests can feed them fixtures.

import { readFile } from 'node:fs/promises';
import { join } from 'node:path';

export const MIN_IMAGE_WIDTH = 1200;
const SITE = 'https://gamersxpress.com';

// Google: Discover needs a large image at least 1200 px wide; the other
// article images (4:3 and 1:1 crops) need at least 50,000 pixels.
export const MIN_COVER_PIXELS = 50_000;

/** {width, height} of a WebP, PNG or JPEG image, or null if the format is unknown. */
export function imageSize(buf) {
  if (buf.length >= 30 && buf.toString('ascii', 0, 4) === 'RIFF' && buf.toString('ascii', 8, 12) === 'WEBP') {
    const chunk = buf.toString('ascii', 12, 16);
    if (chunk === 'VP8X') return { width: 1 + buf.readUIntLE(24, 3), height: 1 + buf.readUIntLE(27, 3) };
    if (chunk === 'VP8 ') return { width: buf.readUInt16LE(26) & 0x3fff, height: buf.readUInt16LE(28) & 0x3fff };
    if (chunk === 'VP8L') {
      const bits = buf.readUInt32LE(21);
      return { width: 1 + (bits & 0x3fff), height: 1 + ((bits >>> 14) & 0x3fff) };
    }
    return null;
  }
  if (buf.length >= 24 && buf.readUInt32BE(0) === 0x89504e47)
    return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20) };
  if (buf.length >= 4 && buf[0] === 0xff && buf[1] === 0xd8) {
    let i = 2;
    while (i + 9 < buf.length) {
      if (buf[i] !== 0xff) return null;
      const marker = buf[i + 1];
      const length = buf.readUInt16BE(i + 2);
      // SOF0..SOF15, except DHT (C4), JPG (C8) and DAC (CC)
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker))
        return { width: buf.readUInt16BE(i + 7), height: buf.readUInt16BE(i + 5) };
      i += 2 + length;
    }
  }
  return null;
}

/** The robots meta problem on any page: it must be noindex or allow large image previews. */
export function robotsProblems(rel, html, { article }) {
  const tags = [...html.matchAll(/<meta\b[^>]*name="robots"[^>]*content="([^"]*)"/g)].map((m) => m[1]);
  if (tags.length !== 1) return [`${rel}: expected exactly 1 robots meta tag, found ${tags.length}`];
  const content = tags[0];
  if (article && !content.includes('max-image-preview:large'))
    return [`${rel}: article robots is "${content}", needs max-image-preview:large`];
  if (!content.includes('noindex') && !content.includes('max-image-preview:large'))
    return [`${rel}: indexable page robots is "${content}", needs max-image-preview:large`];
  return [];
}

function graphNodes(html) {
  const nodes = [];
  for (const m of html.matchAll(/<script\b[^>]*type="application\/ld\+json"[^>]*>([\s\S]*?)<\/script>/g)) {
    let data;
    try {
      data = JSON.parse(m[1]);
    } catch {
      continue; // seo-dist.mjs already reports unparseable JSON-LD
    }
    for (const item of [data].flat()) nodes.push(...(item['@graph'] ?? [item]));
  }
  return nodes;
}

const hasType = (node, type) => [node?.['@type']].flat().includes(type);

/**
 * JSON-LD problems on an article page, and its images: `covers` (og:image and
 * the first NewsArticle image, which Discover shows large) and `crops` (the rest).
 */
export function articleSchemaProblems(rel, html) {
  const problems = [];
  const nodes = graphNodes(html);
  const articles = nodes.filter((n) => hasType(n, 'NewsArticle'));
  if (articles.length !== 1) return { problems: [`${rel}: expected exactly 1 NewsArticle, found ${articles.length}`], covers: [], crops: [] };
  const article = articles[0];
  for (const field of ['headline', 'datePublished', 'dateModified'])
    if (!article[field]) problems.push(`${rel}: NewsArticle has no ${field}`);
  const author = [article.author].flat()[0];
  if (!hasType(author, 'Person') || !author.name || !author.url)
    problems.push(`${rel}: NewsArticle author is not a named Person with a url`);
  const images = [article.image].flat().filter(Boolean).map((i) => (typeof i === 'string' ? i : i.url));
  if (images.length === 0) problems.push(`${rel}: NewsArticle has no image`);
  const crumbs = nodes.find((n) => hasType(n, 'BreadcrumbList'));
  if (!crumbs || (crumbs.itemListElement ?? []).length < 2) problems.push(`${rel}: no BreadcrumbList with at least 2 items`);
  const og = html.match(/<meta\b[^>]*property="og:image"[^>]*content="([^"]*)"/);
  if (!og) problems.push(`${rel}: no og:image`);
  const covers = [...new Set([og?.[1], images[0]].filter(Boolean))];
  const crops = images.slice(1).filter((url) => !covers.includes(url));
  return { problems, covers, crops };
}

/**
 * Size problems for images served from this site (looked up in dist/): each
 * cover at least MIN_IMAGE_WIDTH wide, each crop at least MIN_COVER_PIXELS.
 */
export async function imageSizeProblems(rel, { covers = [], crops = [] }, distDir, cache = new Map()) {
  const problems = [];
  const checks = [...covers.map((url) => [url, true]), ...crops.map((url) => [url, false])];
  for (const [url, isCover] of checks) {
    if (!url.startsWith(`${SITE}/`) && !url.startsWith('/')) {
      problems.push(`${rel}: image ${url} is not on ${SITE}`);
      continue;
    }
    const path = url.startsWith('/') ? url : url.slice(SITE.length);
    if (!cache.has(path)) {
      cache.set(
        path,
        await readFile(join(distDir, decodeURIComponent(path)))
          .then(imageSize)
          .catch(() => 'missing'),
      );
    }
    const size = cache.get(path);
    if (size === 'missing') problems.push(`${rel}: image ${path} is not in dist/`);
    else if (size === null) problems.push(`${rel}: image ${path} has an unreadable format`);
    else if (isCover && size.width < MIN_IMAGE_WIDTH)
      problems.push(`${rel}: cover ${path} is ${size.width} px wide (min ${MIN_IMAGE_WIDTH})`);
    else if (!isCover && size.width * size.height < MIN_COVER_PIXELS)
      problems.push(`${rel}: image ${path} is ${size.width}x${size.height} (min ${MIN_COVER_PIXELS} pixels)`);
  }
  return problems;
}
