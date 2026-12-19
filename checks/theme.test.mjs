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

test('the header has search, the light/dark switch and the burger; no background switch and no RSS icon', () => {
  // Owner requests, 2026-11-29: the RSS icon and the background switch left the header; the light/dark switch stayed.
  for (const gone of ['scene-toggle', 'data-scene-toggle', 'rss.xml']) assert.ok(!header.includes(gone), gone);
  assert.match(header, /<button type="button" class="gx-iconbtn gx-theme" id="theme-toggle" aria-label="Switch theme">/);
  const ids = [...header.slice(header.indexOf('<div class="gx-actions'), header.indexOf('</header>')).matchAll(/<button[^>]*\sid="([^"]+)"/g)].map(([, id]) => id);
  assert.deepEqual(ids, ['theme-toggle', 'search-open', 'menu-toggle']);   // the 2026-12-13 bar: theme, search, burger
});

test('the switch flips between light and dark, saves the choice, and labels what it will do next', () => {
  assert.match(header, /const current = \(\) => \(document\.documentElement\.dataset\.theme === 'light' \? 'light' : 'dark'\);/);
  assert.match(header, /const next = current\(\) === 'dark' \? 'light' : 'dark';/);
  assert.match(header, /localStorage\.setItem\('gx-theme', next\);/);
  assert.match(header, /`Switch to \$\{current\(\) === 'dark' \? 'light' : 'dark'\} mode`/);
  assert.doesNotMatch(header, /prefers-color-scheme/);           // the device setting no longer decides: dark is the default
});

test('the switch wipes the page with a circle, and falls back to a plain change when motion is reduced', () => {
  assert.match(header, /if \(!document\.startViewTransition \|\| calm\.matches \|\| paused\) \{\s*apply\(next\);\s*return;/);
  assert.match(header, /document\.startViewTransition\(\(\) => apply\(next\)\)/);
  // the browser's own cross-fade is off while the script's circle plays
  assert.match(header, /document\.documentElement\.classList\.add\('gx-switching'\);/);
  assert.match(header, /transition\.finished\.finally\(\(\) => document\.documentElement\.classList\.remove\('gx-switching'\)\);/);
  assert.match(gx, /:root\.gx-switching::view-transition-old\(root\), :root\.gx-switching::view-transition-new\(root\) \{ animation: none;/);
});

test('"Pause animations" in the footer also turns the circle off, checked at the moment of the click', () => {
  const click = header.slice(header.indexOf("button?.addEventListener('click'"), header.indexOf('document.startViewTransition(() => apply(next))'));
  // read inside the click handler, not once at load, so pausing on the same page takes effect
  assert.match(click, /const paused = document\.documentElement\.dataset\.motion === 'paused';/);
  assert.ok(click.indexOf('const paused') < click.indexOf('calm.matches || paused'));
  // the footer switch and the pre-paint script use the same attribute and value
  assert.match(read('src/components/Footer.astro'), /root\.dataset\.motion = 'paused';/);
  assert.match(layout, /localStorage\.getItem\('gx-motion'\) === 'paused'\) document\.documentElement\.dataset\.motion = 'paused';/);
});

test('every page starts dark; only a visitor who picked light gets light, before the first paint', () => {
  assert.match(layout, /<html lang="en" data-theme="dark" /);
  assert.match(layout, /if \(localStorage\.getItem\('gx-theme'\) === 'light'\) \{\s*document\.documentElement\.dataset\.theme = 'light';/);
  assert.ok(layout.indexOf("getItem('gx-theme')") < layout.indexOf('<Scenes'));
  assert.match(layout, /<meta name="theme-color" content="#0b0c10" id="gx-theme-color" \/>/);
});

test('the theme switch icon shows the mode it will change to', () => {
  assert.match(gx, /:root\[data-theme='dark'\] \.gx-moon \{ opacity: 0;/);
  assert.match(gx, /:root\[data-theme='dark'\] \.gx-sun \{ opacity: 1;/);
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
  // frosted glass (owner, 2026-12-13): its tint, blur and edge are set for light, dark and the device's dark setting
  assert.match(panel, /background:\s*linear-gradient\([^;]*var\(--frost-top\), var\(--frost-bottom\)\);/);
  assert.match(panel, /backdrop-filter: var\(--frost-blur\);/);
  for (const scope of ['\nmain.gx-reading {', ":root[data-theme='dark'] main.gx-reading {", ":root:not([data-theme='light']) main.gx-reading {"]) {
    const at = gx.indexOf(scope);
    assert.ok(at > -1, scope);
    const rule = gx.slice(at, gx.indexOf('}', at));
    for (const token of ['--frost-top', '--frost-bottom', '--frost-blur', '--frost-edge']) assert.ok(rule.includes(token), `${scope} ${token}`);
  }
  assert.match(panel, /width: min\(1040px, calc\(100% - 24px\)\);/);
  assert.match(panel, /z-index: 1;/);
  assert.match(gx, /@media print \{ main\.gx-reading \{ border: 0; box-shadow: none; \} \}/);
});
