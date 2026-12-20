// The nightly audit merges its own pull request only when checks/audit-guard.mjs finds nothing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { changeProblems, isLockedGuideLine } from './audit-guard.mjs';

const PATH = 'src/content/articles/some-story.md';
const filler = Array.from({ length: 210 }, (_, i) => `word${String.fromCharCode(97 + (i % 26))}`).join(' ');
const FRONT = [
  '---',
  'title: Studio confirms sequel',
  'pubDate: 2026-12-20 09:08:00+00:00',
  'category: gaming-news',
  'hero:',
  '  src: /images/some-story.webp',
  '  alt: A screenshot from the store page',
  '  credit: Studio A/S',
  '---',
].join('\n');
const article = (body, front = FRONT) => `${front}\n${body}\n`;
const withUpdated = (front = FRONT) => front.replace('category:', 'updatedDate: 2026-12-20 18:00:00+00:00\ncategory:');
const BEFORE = article(`The studio said the sequel is in development. The game sold 2 million copies. ${filler}`);
const change = (after, extra = {}) => ({ status: 'M', path: PATH, before: BEFORE, after, ...extra });

test('a wording fix with updatedDate set passes', () => {
  const after = article(`The studio said the sequel is in development. It sold 2 million copies. ${filler}`, withUpdated());
  assert.deepEqual(changeProblems(change(after)), []);
});

test('fixing the hero alt and credit is allowed', () => {
  const front = withUpdated().replace('from the store page', 'from its Steam page').replace('Studio A/S', 'Studio');
  assert.deepEqual(changeProblems(change(article(BEFORE.split('---\n')[2].trim(), front))), []);
});

test('the guard refuses changes outside wording', () => {
  const body = BEFORE.split('---\n')[2].trim();
  const cases = [
    [{ path: 'pipeline/run.py' }, /only files in src\/content\/articles/],
    [{ status: 'D' }, /never added, deleted or renamed/],
    [{ status: 'A' }, /never added, deleted or renamed/],
    [{ after: article(body, withUpdated().replace('confirms sequel', 'Confirms Sequel')) }, /front matter changed/],
    [{ after: article(body) }, /updatedDate is not set/],
    [{ after: article(`${body} It launches in 2027.`, withUpdated()) }, /adds a number: 2027/],
    [{ after: article(`${body} See [the post](https://x.example/p).`, withUpdated()) }, /adds a link/],
    [{ after: article(`${body} He called it "a dream project".`, withUpdated()) }, /adds a quotation: a dream project/],
    [{ after: article('Too short now.', withUpdated()) }, /under 200/],
  ];
  for (const [override, expected] of cases) {
    const problems = changeProblems(change(override.after ?? BEFORE, override));
    assert.ok(problems.some((p) => expected.test(p)), `${expected} not in ${JSON.stringify(problems)}`);
  }
});

// Evergreen guides (format: guide): prices, specs and comparison tables are off limits to the audit.
const GUIDE_FRONT = FRONT.replace('category: gaming-news', 'category: hardware\nformat: guide');
const GUIDE_BODY = [
  '## Best picks',
  '',
  'The RTX 5060 costs ₹32,999 at launch and has 8 GB of memory.',
  '',
  '| Card | Price | Memory |',
  '| --- | --- | --- |',
  '| RTX 5060 | ₹32,999 | 8 GB |',
  '',
  `This card suits most players who want a simple upgrade path. ${filler}`,
].join('\n');
const GUIDE_BEFORE = article(GUIDE_BODY, GUIDE_FRONT);
const guideChange = (body) => ({ status: 'M', path: PATH, before: GUIDE_BEFORE, after: article(body, withUpdated(GUIDE_FRONT)) });

test('in a guide, wording away from prices, specs and tables may change', () => {
  const body = GUIDE_BODY.replace('suits most players who want', 'suits players who want');
  assert.deepEqual(changeProblems(guideChange(body)), []);
});

test('in a guide, prices, specs and table rows are locked', () => {
  const edits = [
    GUIDE_BODY.replace('The RTX 5060 costs', 'The RTX 5060 sells for'), // a price sentence reworded
    GUIDE_BODY.replace('| RTX 5060 | ₹32,999 | 8 GB |\n', ''), // a table row deleted
    GUIDE_BODY.replace('| Card | Price | Memory |', '| Card | Price (INR) | Memory |'), // the table header changed
  ];
  for (const body of edits) {
    const problems = changeProblems(guideChange(body));
    assert.ok(problems.some((p) => /guide line with a price, spec or table/.test(p)), JSON.stringify(problems));
  }
});

test('the same edit in a news article is not locked', () => {
  const news = article(GUIDE_BODY, FRONT);
  const after = article(GUIDE_BODY.replace('The RTX 5060 costs', 'The RTX 5060 sells for'), withUpdated());
  assert.deepEqual(changeProblems({ status: 'M', path: PATH, before: news, after }), []);
});

test('the locked-line patterns', () => {
  for (const line of ['| a | b |', 'Costs Rs. 4,999 now', 'about ₹1.2 lakh', '16 GB DDR5', 'a 165Hz panel', 'Ryzen 7 9800X3D', 'a 750W supply']) {
    assert.ok(isLockedGuideLine(line), line);
  }
  for (const line of ['Pick the one that fits your desk.', 'It launched in 2026.']) assert.ok(!isLockedGuideLine(line), line);
});
