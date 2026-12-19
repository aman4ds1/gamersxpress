import { readdir, readFile } from 'node:fs/promises';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { sceneProblems } from './scenes-dist.mjs';
import { articleSchemaProblems, imageSizeProblems, robotsProblems, MIN_IMAGE_WIDTH, MIN_COVER_PIXELS } from './seo-article.mjs';

const distDir = fileURLToPath(new URL('../dist', import.meta.url));

async function findHtmlFiles(dir) {
  const entries = await readdir(dir, { withFileTypes: true });
  const files = [];
  for (const entry of entries) {
    const full = join(dir, entry.name);
    if (entry.isDirectory()) files.push(...(await findHtmlFiles(full)));
    else if (entry.name.endsWith('.html')) files.push(full);
  }
  return files;
}

const files = await findHtmlFiles(distDir);
if (files.length === 0) {
  console.error('seo-dist: no HTML files found in dist/ (run `npm run build` first)');
  process.exit(1);
}

const errors = [];
const imageSizes = new Map();
let articleCount = 0;
for (const file of files) {
  const html = await readFile(file, 'utf8');
  const rel = relative(distDir, file).replaceAll('\\', '/');

  const h1Count = (html.match(/<h1\b/g) ?? []).length;
  if (h1Count !== 1) errors.push(`${rel}: expected exactly 1 <h1>, found ${h1Count}`);

  const canonicalCount = (html.match(/<link\b[^>]*rel="canonical"/g) ?? []).length;
  if (canonicalCount !== 1)
    errors.push(`${rel}: expected exactly 1 canonical tag, found ${canonicalCount}`);

  errors.push(...sceneProblems(rel, html));

  const isArticle = /^news\/[^/]+\/index\.html$/.test(rel);
  errors.push(...robotsProblems(rel, html, { article: isArticle }));
  if (isArticle) {
    articleCount += 1;
    const { problems, covers, crops } = articleSchemaProblems(rel, html);
    errors.push(...problems, ...(await imageSizeProblems(rel, { covers, crops }, distDir, imageSizes)));
  }
  const consentDefaults = (html.match(/gtag\('consent', 'default'/g) ?? []).length;
  if (consentDefaults !== 1) errors.push(`${rel}: expected exactly 1 consent default, found ${consentDefaults}`);
  const bannerCount = (html.match(/id="gx-consent"/g) ?? []).length;
  if (bannerCount !== 1) errors.push(`${rel}: expected exactly 1 cookie banner, found ${bannerCount}`);
  const tagCount = (html.match(/googletagmanager\.com\/gtag\/js\?id=G-NC7DCQ7KT1/g) ?? []).length;
  if (tagCount !== 1) errors.push(`${rel}: expected exactly 1 Google Analytics script, found ${tagCount}`);
  const configCount = (html.match(/gtag\('config', 'G-NC7DCQ7KT1'\)/g) ?? []).length;
  if (configCount !== 1) errors.push(`${rel}: expected exactly 1 Google Analytics config call, found ${configCount}`);
  if (/GTM-|gtm\.js/.test(html)) errors.push(`${rel}: the old Tag Manager code is still on the page`);

  const jsonLdBlocks = [
    ...html.matchAll(
      /<script\b[^>]*type="application\/ld\+json"[^>]*>([\s\S]*?)<\/script>/g,
    ),
  ];
  if (jsonLdBlocks.length === 0) errors.push(`${rel}: no JSON-LD block`);
  jsonLdBlocks.forEach((match, index) => {
    try {
      JSON.parse(match[1]);
    } catch (error) {
      errors.push(`${rel}: JSON-LD #${index + 1} unparseable: ${error.message}`);
    }
  });
}

if (errors.length > 0) {
  for (const error of errors) console.error(`✗ ${error}`);
  console.error(`seo-dist: ${errors.length} problem(s) in ${files.length} page(s)`);
  process.exit(1);
}
if (articleCount === 0) {
  console.error('seo-dist: no article pages found under dist/news/');
  process.exit(1);
}
console.log(`seo-dist: ${files.length} page(s) OK — 1 H1, 1 canonical, parseable JSON-LD, the right background scene, one Google tag, one consent default and one cookie banner`);
console.log(
  `seo-dist: ${articleCount} article(s) OK — robots max-image-preview:large, NewsArticle with a named Person author, BreadcrumbList, cover images at least ${MIN_IMAGE_WIDTH} px wide, other article images at least ${MIN_COVER_PIXELS} pixels`,
);
