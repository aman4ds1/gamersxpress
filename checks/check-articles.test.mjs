import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseArticle, checkArticle, checkArticles, countWords, LIMITS, badInternalLink } from './check-articles.mjs';

const FILLER = Array.from({ length: 320 }, (_, index) => `word${index}`).join(' ');

function rawArticle(overrides = {}) {
  const {
    title = 'A well written sample headline that fits within sixty five',
    description = 'A sample description that is comfortably inside the required seventy to one hundred sixty character range.',
    body = '## Section one\n\n' + FILLER,
    sources = ['One', 'Two'],
    image,
    imageAlt,
  } = overrides;
  const lines = ['---', `title: "${title}"`, `description: "${description}"`, 'pubDate: 2026-10-01'];
  if (image) lines.push(`image: ${image}`);
  if (imageAlt) lines.push(`imageAlt: "${imageAlt}"`);
  lines.push('sources:');
  for (const name of sources) {
    lines.push(`  - name: ${name}`);
    lines.push('    url: https://example.com/x');
  }
  lines.push('---', '', body);
  return lines.join('\n');
}

function check(overrides, slug = 'sample-article') {
  return checkArticle(parseArticle(rawArticle(overrides), slug));
}

test('good article passes all checks', () => {
  const result = check({});
  assert.deepEqual(result.issues, []);
});

test('title at exactly 65 characters passes, 66 fails', () => {
  assert.deepEqual(check({ title: 'a'.repeat(65) }).issues, []);
  const result = check({ title: 'a'.repeat(66) });
  assert.equal(result.issues.length, 1);
  assert.match(result.issues[0], /title is 66 characters \(max 65\)/);
});

test('missing title fails', () => {
  const raw = rawArticle().replace(/^title: .*$/m, '');
  const result = checkArticle(parseArticle(raw, 'sample-article'));
  assert.ok(result.issues.some((issue) => issue === 'missing title'));
});

test('description length boundaries', () => {
  assert.deepEqual(check({ description: 'd'.repeat(70) }).issues, []);
  assert.deepEqual(check({ description: 'd'.repeat(160) }).issues, []);
  assert.match(check({ description: 'd'.repeat(69) }).issues[0], /must be 70-160/);
  assert.match(check({ description: 'd'.repeat(161) }).issues[0], /must be 70-160/);
});

test('fewer than two sources fails', () => {
  const result = check({ sources: ['Only one'] });
  assert.equal(result.issues.length, 1);
  assert.match(result.issues[0], /has 1 source\(s\) \(min 2\)/);
});

test('image without imageAlt fails, with imageAlt passes', () => {
  const withoutAlt = check({ image: '/images/sample.jpg' });
  assert.equal(withoutAlt.issues.length, 1);
  assert.match(withoutAlt.issues[0], /image is set without imageAlt/);
  const withAlt = check({ image: '/images/sample.jpg', imageAlt: 'A sample image' });
  assert.deepEqual(withAlt.issues, []);
});

test('body word count boundaries', () => {
  const twoHundred = Array.from({ length: 200 }, () => 'word').join(' ');
  assert.equal(countWords(twoHundred), 200);
  assert.deepEqual(check({ body: twoHundred }).issues, []);
  const oneNinetyNine = Array.from({ length: 199 }, () => 'word').join(' ');
  assert.match(check({ body: oneNinetyNine }).issues[0], /body has 199 words \(min 200\)/);
});

test('content limits are read from pipeline/config.yaml', () => {
  assert.deepEqual(LIMITS, {
    maxTitle: 65,
    minDescription: 70,
    maxDescription: 160,
    minWords: 200,
  });
});

test('wrapped multi-line description is read in full by the YAML parser', () => {
  const description =
    'Marvel Tokon: Fighting Souls has revealed its Year 1 DLC roster, bringing new fighters and stages to the tag-team brawler over the coming months.';
  const wrapped = [
    '---',
    'title: "A well written sample headline that fits within sixty five"',
    "description: 'Marvel Tokon: Fighting Souls has revealed its Year 1 DLC roster, bringing",
    "  new fighters and stages to the tag-team brawler over the coming months.'",
    'pubDate: 2026-10-01',
    'sources:',
    '  - name: One',
    '    url: https://example.com/x',
    '  - name: Two',
    '    url: https://example.com/y',
    '---',
    '',
    '## Section one',
    '',
    FILLER,
  ].join('\n');

  const article = parseArticle(wrapped, 'wrapped');
  assert.equal(article.frontmatter.description, description);
  assert.deepEqual(article.parseErrors, []);

  const result = checkArticle(article);
  assert.equal(result.descLength, description.length);
  assert.ok(!result.issues.some((issue) => issue.includes('description')));
});

test('more than one H1 in the body fails', () => {
  const result = check({ body: '# First heading\n\n# Second heading\n\n' + FILLER });
  assert.ok(result.issues.some((issue) => /body has 2 H1 headings/.test(issue)));
  const singleH1 = check({ body: '# Only heading\n\n' + FILLER });
  assert.ok(!singleH1.issues.some((issue) => issue.includes('H1')));
});

test('skipped heading levels fail, consecutive levels pass', () => {
  const skip = check({ body: '## Section\n\n#### Skipped\n\n' + FILLER });
  assert.ok(skip.issues.some((issue) => /heading levels skip: h2 -> h4/.test(issue)));
  const ok = check({ body: '## Section\n\n### Subsection\n\n' + FILLER });
  assert.deepEqual(ok.issues, []);
});

test('duplicate titles and slugs are reported on both articles', () => {
  const same = parseArticle(rawArticle(), 'same-title');
  const results = checkArticles([same, parseArticle(rawArticle(), 'other')]);
  assert.ok(results[0].issues.some((issue) => issue.startsWith('duplicate title')));
  assert.ok(results[1].issues.some((issue) => issue.startsWith('duplicate title')));

  const dupSlug = checkArticles([
    parseArticle(rawArticle(), 'twin'),
    parseArticle(rawArticle({ title: 'A different title entirely for the second article' }), 'twin'),
  ]);
  assert.ok(dupSlug[0].issues.some((issue) => issue.startsWith('duplicate slug')));
  assert.ok(dupSlug[1].issues.some((issue) => issue.startsWith('duplicate slug')));
});

test('missing frontmatter is reported', () => {
  const result = checkArticle(parseArticle('# no frontmatter here', 'broken'));
  assert.ok(result.issues.some((issue) => issue === 'missing frontmatter block'));
});

function withHero(hero) {
  const raw = rawArticle().replace('sources:', `hero:\n${hero}\nsources:`);
  return checkArticle(parseArticle(raw, 'sample-article'));
}

const GOOD_HERO = [
  '  src: /images/sample-article.webp',
  '  alt: A person holding a console in a living room',
  '  credit: Nintendo',
  '  license: Press kit',
  '  width: 1200',
  '  height: 700',
].join('\n');

test('a complete hero passes and no hero is fine', () => {
  assert.deepEqual(withHero(GOOD_HERO).issues, []);
  assert.deepEqual(check({}).issues, []);
});

test('each required hero field is needed', () => {
  for (const key of ['src', 'alt', 'credit', 'license']) {
    const without = GOOD_HERO.split('\n').filter((line) => !line.startsWith(`  ${key}:`)).join('\n');
    assert.ok(withHero(without).issues.includes(`hero.${key} is missing`), key);
  }
});

test('hero.src must be one of our own webp files', () => {
  for (const src of ['https://other.example/x.webp', '/covers/x.webp', '/images/Sample.webp', '/images/sample.jpg']) {
    const hero = GOOD_HERO.replace('/images/sample-article.webp', src);
    assert.match(withHero(hero).issues.join(' '), /hero\.src must be a local/, src);
  }
});

test('a hero that is not an object is refused', () => {
  const raw = rawArticle().replace('sources:', 'hero: a photo\nsources:');
  const result = checkArticle(parseArticle(raw, 'sample-article'));
  assert.match(result.issues.join(' '), /hero must be an object/);
});

test('hero title and links are checked when present', () => {
  assert.deepEqual(withHero(GOOD_HERO + '\n  title: A photo of a console\n  licenseUrl: https://creativecommons.org/licenses/by/4.0/\n  sourceUrl: https://commons.wikimedia.org/wiki/File:X.jpg').issues, []);
  assert.match(withHero(GOOD_HERO + '\n  licenseUrl: http://creativecommons.org/licenses/by/4.0/').issues.join(' '), /hero\.licenseUrl must be an https link/);
  assert.match(withHero(GOOD_HERO + '\n  sourceUrl: not-a-link').issues.join(' '), /hero\.sourceUrl must be an https link/);
  assert.match(withHero(GOOD_HERO + '\n  title: ' + 'x'.repeat(201)).issues.join(' '), /hero\.title must be a string/);
});

// --- internal links (2026-12-17): a bad /news/ link fails the check, like pipeline/link.py's rule ---------------

test('a link on a platform, store or everyday word fails, whatever it points to', () => {
  assert.match(badInternalLink('PC', 'NieR: Automata update inflates PC file size to 366GB'), /blocked/);
  assert.match(badInternalLink('game', 'Twin Peaks gets an official isometric adventure game'), /blocked/);
  assert.match(badInternalLink('Switch', 'Nintendo has no plans for another Nintendo Switch 2 price hike'), /blocked/);
  assert.match(badInternalLink('Early Access', 'State of Decay 3 enters Early Access on March 2, 2027'), /blocked/);
});

test('a link must name what its target headline is about', () => {
  assert.equal(badInternalLink('Path of Exile 2', 'Path of Exile 2 launches on December 11, 2026'), null);
  assert.match(badInternalLink('Path of Exile 2', 'Mega Man: Dual Override launches on April 23, 2027'), /not what/);
  assert.match(badInternalLink('Path of Exile 2', undefined), /missing article/);
});

test('checkArticles reports every bad internal link and passes the good ones', () => {
  const page = (slug, title, body) => ({ slug, frontmatter: { title }, body, parseErrors: [] });
  const results = checkArticles([
    page('tp', 'Twin Peaks gets an official isometric adventure game', 'x'),
    page('mm', 'Mega Man launches', 'The [game](/news/tp) is on [PC](/news/tp). [Twin Peaks](/news/tp) fans can play.'),
  ]);
  const linkIssues = results[1].issues.filter((issue) => issue.startsWith('bad internal link'));
  assert.equal(linkIssues.length, 2);
});

test('a draft checked on its own may link to a published article, not to a missing one', () => {
  const draft = parseArticle(rawArticle({ body: `## One\n\n[Halo](/news/halo-news) ${FILLER}` }), 'draft');
  const published = parseArticle(rawArticle({ title: 'The next Halo game is made by a new studio here' }), 'halo-news');
  assert.deepEqual(checkArticles([draft], [published]).map((result) => result.issues), [[]]);
  assert.match(checkArticles([draft])[0].issues[0], /links to a missing article/);
});
