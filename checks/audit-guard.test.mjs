// The nightly audit merges its own pull request only when checks/audit-guard.mjs finds nothing.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { changeProblems } from './audit-guard.mjs';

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
