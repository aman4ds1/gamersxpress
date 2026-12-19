import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const read = (path) => readFileSync(join(ROOT, path), 'utf8');
const header = read('src/components/Header.astro');
const css = read('src/styles/menu.css');
const gx = read('src/styles/gx.css');

const layout = read('src/layouts/BaseLayout.astro');
// The pre-paint script is the inline script that sets data-js. Find it by content: the Google snippet is also inline now.
const prePaint = (() => {
  const at = layout.indexOf("setAttribute('data-js'");
  const start = layout.lastIndexOf('<script is:inline>', at);
  return layout.slice(start, layout.indexOf('</script>', at));
})();
const search = read('src/components/SearchPopup.astro');
const script = header.slice(header.indexOf('<script>'));
// A multi-line @media block, found at the start of a line (the same queries also appear as one-line rules).
const block = (source, query) => {
  const match = new RegExp(`\\n@media ${query.replace(/[()]/g, '\\$&')} \\{\\n([\\s\\S]*?)\\n\\}`).exec(source);
  assert.ok(match, `no multi-line ${query} block`);
  return match[1];
};
const narrowBlock = block(css, '(max-width: 1059px)');

test('the burger is a labelled button that controls the menu and is the last button in the bar', () => {
  assert.match(header, /<button type="button" class="gx-iconbtn gx-burger" id="menu-toggle" aria-label="Menu" aria-expanded="false" aria-controls="gx-menu">/);
  assert.match(header, /<span class="gx-burger-bars" aria-hidden="true"><i><\/i><i><\/i><i><\/i><\/span>/);
  const actions = header.slice(header.indexOf('<div class="gx-actions'), header.indexOf('</header>'));
  assert.ok(actions.indexOf('id="search-open"') < actions.indexOf('id="menu-toggle"'));
});

test('the main nav is the menu: it has the id the burger controls and keeps its label', () => {
  assert.match(header, /<nav id="gx-menu" class="gx-nav" aria-label="Main">/);
  assert.doesNotMatch(header, /gx-menu-extras|data-scene-name/);   // the background switch left the menu with the switches
});

test('below 1060px the links collapse, and the JavaScript uses the very same breakpoint', () => {
  assert.match(css, /@media \(max-width: 1059px\) \{/);
  assert.match(script, /window\.matchMedia\('\(max-width: 1059px\)'\)/);
  assert.match(css, /\.gx-burger \{ display: none; \}/);                                   // hidden by default, so wide screens never show it
  assert.match(narrowBlock, /:root\[data-js\] \.gx-burger \{ display: inline-flex; \}/);
});

test('nothing hides a link unless JavaScript is on (every collapsing rule is scoped to data-js)', () => {
  const withoutComments = css.replace(/\/\*[\s\S]*?\*\//g, '');
  const rules = [...withoutComments.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(([, selector, body]) => ({ selector: selector.trim(), body }));
  // rules that hide the nav itself or its links (not the decorative glide panel or the icons inside the links)
  const hiding = rules.filter(({ selector, body }) => /display: none/.test(body) && /\.gx-nav( a)?$/.test(selector));
  assert.ok(hiding.length >= 1, 'the nav is collapsed on narrow screens');
  for (const { selector } of hiding) assert.ok(selector.startsWith(':root[data-js] '), `${selector} must be scoped to data-js`);
});

test('the data-js flag is set before the page first paints, in the pre-paint script', () => {
  assert.match(prePaint, /document\.documentElement\.setAttribute\('data-js', ''\);/);
  assert.ok(layout.indexOf("setAttribute('data-js'") < layout.indexOf('<body'));
});

test('the open menu is a solid panel directly under the header, above the page and below the search popup', () => {
  const panel = /:root\[data-js\] \.gx-bar\[data-menu-open\] \.gx-nav \{([^}]*)\}/.exec(narrowBlock)[1];
  for (const part of ['display: flex', 'position: absolute', 'left: 0', 'right: 0', 'top: 100%', 'flex-direction: column', 'background: var(--hx-menu-bg)', 'overflow-y: auto']) {
    assert.ok(panel.includes(part), part);
  }
  // the panel's background is opaque in both themes (gradients of solid colours, no transparency)
  for (const value of [...css.matchAll(/--hx-menu-bg: ([^;]+);/g)].map(([, v]) => v)) {
    assert.match(value, /^linear-gradient\(180deg, #[0-9a-f]{6}, #[0-9a-f]{6}\)$/, value);
  }
  const z = Number(/z-index: (\d+)/.exec(panel)[1]);
  const bar = Number(/\n\.gx-bar \{[^}]*z-index: (\d+)/.exec(css)[1]);
  assert.ok(bar < z, `${bar} < ${z}`);
  // the search popup is a modal <dialog> in the browser's top layer, so it is above the menu without a z-index
  assert.match(search, /panel\.showModal\(\);/);
});

test('menu links are tall tap targets and the current page is clearly marked', () => {
  const tap = Number(/:root\[data-js\] \.gx-bar \.gx-nav a \{[^}]*min-height: (\d+)px;/.exec(narrowBlock)[1]);
  assert.ok(tap >= 48, `menu links are ${tap}px tall`);
  // the current page is a filled amber panel with dark text, in the bar and in the menu
  assert.match(css, /\.gx-nav a\[aria-current='page'\] \{ color: #111216; \}/);
  assert.match(css, /\.gx-nav a\[aria-current='page'\]::before \{[^}]*background: linear-gradient\(180deg, var\(--hx-amber-hi\)/);
});

test('the bar stays on one row on small screens', () => {
  assert.match(narrowBlock, /:root\[data-js\] \.gx-bar-row \{ flex-wrap: nowrap;/);
  const phone = block(css, '(max-width: 480px)');
  assert.match(phone, /\.gx-bar \.gx-iconbtn \{ width: 44px; min-width: 44px; height: 44px;/);   // 44px touch targets on phones
  assert.match(phone, /\.gx-logo-tag \{ display: none; \}/);
  const tiny = block(css, '(max-width: 350px)');
  assert.match(tiny, /\.gx-bar \.gx-iconbtn \{ width: 38px; min-width: 38px; height: 38px; \}/);
  assert.match(block(css, '(max-width: 380px)'), /\.gx-logo-name \{ font-size: 10px; \}/);
  for (const name of ['gx-logo', 'gx-logo-name', 'gx-logo-tag', 'gx-actions']) assert.ok(header.includes(name), name);
});

test('the header stays on screen while scrolling on phones too', () => {
  assert.match(css, /\n\.gx-bar \{[^}]*position: sticky;\s*top: 0;/);
  // nothing in the other stylesheets takes the bar out of sticky
  for (const file of ['gx.css', 'global.css', 'home.css']) {
    assert.doesNotMatch(read(`src/styles/${file}`), /\.gx-bar[^{,]*\{[^}]*position: (relative|static)/, file);
  }
});

test('the script opens and closes the menu and keeps its state announced', () => {
  assert.match(script, /bar\.toggleAttribute\('data-menu-open', open\);/);
  assert.match(script, /menuButton\.setAttribute\('aria-expanded', String\(open\)\);/);
  assert.match(script, /menuButton\.setAttribute\('aria-label', open \? 'Close menu' : 'Menu'\);/);
  assert.match(script, /menuButton\.addEventListener\('click', \(event\) => \{\s*setMenu\(!menuOpen\(\)\);/);
});

test('Escape closes it and returns focus; tapping outside or a link closes it; a keyboard open moves focus in', () => {
  assert.match(script, /event\.key === 'Escape' && menuOpen\(\)\) \{\s*setMenu\(false\);\s*menuButton\.focus\(\);/);
  assert.match(script, /if \(menuOpen\(\) && !bar\.contains\(event\.target as Node\)\) setMenu\(false\);/);
  assert.match(script, /menu\.addEventListener\('click', \(event\) => \{\s*if \(\(event\.target as HTMLElement\)\.closest\('a'\)\) setMenu\(false\);/);
  assert.match(script, /\(event as MouseEvent\)\.detail === 0\) menu\.querySelector<HTMLElement>\('a'\)\?\.focus\(\);/);
});

test('growing past the breakpoint closes the menu so the inline bar is clean', () => {
  assert.match(script, /narrow\.addEventListener\('change', \(\) => \{\s*if \(!narrow\.matches\) setMenu\(false\);/);
});

test('the menu and the search popup never stay open together, in either direction', () => {
  assert.match(script, /if \(open\) document\.dispatchEvent\(new CustomEvent\('gx-overlay', \{ detail: 'menu' \}\)\);/);
  assert.match(script, /document\.addEventListener\('gx-overlay', \(event\) => \{\s*if \(\(event as CustomEvent\)\.detail !== 'menu' && menuOpen\(\)\) setMenu\(false\);/);
  assert.match(search, /document\.dispatchEvent\(new CustomEvent\('gx-overlay', \{ detail: 'search' \}\)\);/);
  assert.match(search, /document\.addEventListener\('gx-overlay', \(event\) => \{\s*if \(\(event as CustomEvent\)\.detail !== 'search'\) close\(\);/);
});



test('motion is optional: the burger and the panel animate only when allowed', () => {
  assert.match(css, /@media \(prefers-reduced-motion: no-preference\) \{\s*@keyframes gx-menu-in/);
  assert.match(css, /@media \(prefers-reduced-motion: reduce\) \{\s*\.gx-burger-bars i, [^{]*\{ transition: none; \}/);
  assert.match(css, /\.gx-burger-bars i \{[^}]*transition: transform 0\.18s[^;]*opacity 0\.18s[^;]*top 0\.18s/);
});

test('the burger turns into an X and the stylesheet loads nothing from outside', () => {
  assert.match(css, /\.gx-burger\[aria-expanded='true'\] \.gx-burger-bars i:nth-child\(1\) \{ top: 6px; transform: rotate\(45deg\); \}/);
  assert.match(css, /\.gx-burger\[aria-expanded='true'\] \.gx-burger-bars i:nth-child\(2\) \{ opacity: 0; \}/);
  assert.match(css, /\.gx-burger\[aria-expanded='true'\] \.gx-burger-bars i:nth-child\(3\) \{ top: 6px; transform: rotate\(-45deg\); \}/);
  assert.doesNotMatch(css, /https?:\/\/|@import|url\(/);
  assert.match(read('src/styles/global.css'), /@import "\.\/menu\.css";/);
  assert.match(css, /@media print \{ \.gx-burger \{ display: none; \} \}/);
});
