// The main nav lists a category only once its page has MIN_NAV_ARTICLES stories (src/data/categories.ts); the page
// itself is still built. Reads the built site: run `npm run build` first. Skipped when dist/ is missing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { join } from 'node:path';

const ROOT = join(import.meta.dirname, '..');
const DIST = join(ROOT, 'dist');
const built = { skip: existsSync(join(DIST, 'index.html')) ? false : 'no dist/ (run npm run build first)' };

const MIN = Number(readFileSync(join(ROOT, 'src/data/categories.ts'), 'utf8').match(/MIN_NAV_ARTICLES = (\d+)/)?.[1]);
const header = readFileSync(join(ROOT, 'src/components/Header.astro'), 'utf8');
/** The categories the nav may offer, from Header.astro's navItems. */
const navCategories = [...header.matchAll(/href: '\/category\/([a-z0-9-]+)'/g)].map((match) => match[1]);

/** The category slugs linked from a page's main nav. */
function navLinks(file) {
  const html = readFileSync(join(DIST, file), 'utf8');
  const nav = html.match(/<nav id="gx-menu"[^>]*>([\s\S]*?)<\/nav>/)?.[1];
  assert.ok(nav, `${file} has no main nav`);
  return [...nav.matchAll(/href="\/category\/([a-z0-9-]+)\/?"/g)].map((match) => match[1]);
}

/** The story count a built category page states ("12 stories, newest first"). */
function storyCount(category) {
  const html = readFileSync(join(DIST, 'category', category, 'index.html'), 'utf8');
  const count = html.match(/<p>(\d+) stor(?:y|ies), newest first/)?.[1];
  assert.ok(count !== undefined, `dist/category/${category}/ states no story count`);
  return Number(count);
}

test('the threshold is set', () => {
  assert.ok(MIN >= 1, 'MIN_NAV_ARTICLES not found in src/data/categories.ts');
  assert.ok(navCategories.length >= 4, 'navItems lists no categories');
});

test('the nav shows exactly the categories with enough stories', built, () => {
  const expected = navCategories.filter((category) => storyCount(category) >= MIN);
  for (const file of ['index.html', join('category', 'pc', 'index.html'), join('search', 'index.html')]) {
    if (!existsSync(join(DIST, file))) continue;
    assert.deepEqual(navLinks(file), expected, `${file}: nav categories`);
  }
});

test('no page links a category with fewer stories from its nav', built, () => {
  const thin = navCategories.filter((category) => storyCount(category) < MIN);
  const pages = readdirSync(join(DIST, 'category'));
  for (const page of pages) {
    const file = join('category', page, 'index.html');
    if (!existsSync(join(DIST, file))) continue;
    for (const category of thin) assert.ok(!navLinks(file).includes(category), `${file} links /category/${category}`);
  }
});

test('a hidden category is still built and reachable by its URL', built, () => {
  for (const category of navCategories) {
    assert.ok(existsSync(join(DIST, 'category', category, 'index.html')), `dist/category/${category}/ was not built`);
  }
});
