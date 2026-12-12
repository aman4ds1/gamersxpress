import test from 'node:test';
import assert from 'node:assert/strict';
import { withSlash, fixLinks } from '../src/integrations/site-finish.mjs';

test('page links get a trailing slash, keeping fragments and queries', () => {
  assert.equal(withSlash('/about'), '/about/');
  assert.equal(withSlash('/about#editor'), '/about/#editor');
  assert.equal(withSlash('/search?q=halo'), '/search/?q=halo');
  assert.equal(withSlash('/news/arc-raiders'), '/news/arc-raiders/');
});

test('files, the root, slashed and outside links are left alone', () => {
  for (const href of ['/', '/news/', '/rss.xml', '/favicon.ico', '/_astro/x.css', '//cdn.example/a', 'https://x.com/a', '#top']) {
    assert.equal(withSlash(href), href);
  }
});

test('only anchor hrefs are rewritten', () => {
  const html = '<link rel="icon" href="/favicon"><a class="x" href="/about">A</a><a href="https://gamersxpress.com/x">B</a>';
  assert.equal(
    fixLinks(html),
    '<link rel="icon" href="/favicon"><a class="x" href="/about/">A</a><a href="https://gamersxpress.com/x">B</a>',
  );
});
