import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const read = (path) => readFileSync(join(ROOT, path), 'utf8');
const header = read('src/components/Header.astro');
const layout = read('src/layouts/BaseLayout.astro');
const global = read('src/styles/global.css');
const scenes = read('src/styles/scenes.css');
const gx = read('src/styles/gx.css');

test('the header has no light/dark switch, no background switch and no RSS icon: only search and the burger', () => {
  // Owner request, 2026-11-29: the site is always dark, so there is nothing to switch.
  for (const gone of ['theme-toggle', 'scene-toggle', 'data-scene-toggle', 'gx-theme', 'rss.xml']) assert.ok(!header.includes(gone), gone);
  const ids = [...header.slice(header.indexOf('<div class="gx-actions'), header.indexOf('</header>')).matchAll(/<button[^>]*\sid="([^"]+)"/g)].map(([, id]) => id);
  assert.deepEqual(ids, ['search-open', 'menu-toggle']);
});





test('every page is dark from the first paint, whatever the device or an old saved choice says', () => {
  assert.match(layout, /<html lang="en" data-theme="dark" /);
  assert.doesNotMatch(layout, /gx-theme/);                       // a light choice saved by the old switch is ignored
  assert.doesNotMatch(layout, /prefers-color-scheme: light/);
  assert.match(layout, /<meta name="theme-color" content="#0b0c10" \/>/);
});

test('every colour exists for the chosen theme and for the device setting, and they match', () => {
  assert.match(global, /:root\[data-theme='dark'\] \{/);
  assert.match(global, /@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme='light'\]\) \{/);
  // the custom properties inside each dark block (the device one is indented two more spaces)
  const tokens = (selector, close) => {
    const from = global.indexOf(selector) + selector.length;
    return global.slice(from, global.indexOf(close, from));
  };
  const explicit = tokens(":root[data-theme='dark'] {", '\n}');
  const device = tokens(":root:not([data-theme='light']) {", '\n  }');
  assert.equal(explicit.replace(/\s+/g, ' '), device.replace(/\s+/g, ' '), 'the two dark blocks are identical');
  assert.match(scenes, /:root\[data-theme='dark'\] \.gx-scene \{/);
  assert.match(scenes, /@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme='light'\]\) \.gx-scene \{/);
});



test('the solid panel is for article pages only, so the animation never runs behind the text being read', () => {
  const news = read('src/pages/news/[id].astro');
  assert.match(news, /<BaseLayout\s+reading\s+title=/);
  assert.match(layout, /class:list=\{\["flex-1", \{ "gx-reading": reading \}\]\}/);
  assert.equal((read('src/pages/index.astro').match(/\breading\b/g) || []).length, 0, 'home page has no panel');
  const panel = /\nmain\.gx-reading \{([^}]*)\}/.exec(gx)[1];
  // the panel's look comes from theme tokens: frosted glass in light, the 70% surface in both dark modes
  assert.match(panel, /background: var\(--panel-bg\);/);
  assert.match(panel, /backdrop-filter: var\(--panel-blur\);/);
  assert.equal((global.match(/--panel-bg: color-mix\(in srgb, var\(--surface\) 70%, transparent\);/g) || []).length, 2);
  assert.equal((global.match(/--panel-blur: blur\(14px\) saturate\(115%\);/g) || []).length, 2);
  assert.match(global, /:root \{[^}]*--panel-bg: [^;]+;/);
  assert.match(panel, /width: min\(1040px, calc\(100% - 24px\)\);/);
  assert.match(panel, /z-index: 1;/);
  assert.match(gx, /@media print \{ main\.gx-reading \{ border: 0; box-shadow: none; \} \}/);
});
