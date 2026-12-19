import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { imageSize, robotsProblems, articleSchemaProblems, imageSizeProblems } from './seo-article.mjs';

function webpVp8x(width, height) {
  const buf = Buffer.alloc(30);
  buf.write('RIFF', 0, 'ascii');
  buf.write('WEBP', 8, 'ascii');
  buf.write('VP8X', 12, 'ascii');
  buf.writeUIntLE(width - 1, 24, 3);
  buf.writeUIntLE(height - 1, 27, 3);
  return buf;
}

function webpVp8(width, height) {
  const buf = Buffer.alloc(30);
  buf.write('RIFF', 0, 'ascii');
  buf.write('WEBP', 8, 'ascii');
  buf.write('VP8 ', 12, 'ascii');
  buf.writeUInt16LE(width, 26);
  buf.writeUInt16LE(height, 28);
  return buf;
}

function webpVp8l(width, height) {
  const buf = Buffer.alloc(30);
  buf.write('RIFF', 0, 'ascii');
  buf.write('WEBP', 8, 'ascii');
  buf.write('VP8L', 12, 'ascii');
  buf.writeUInt32LE(((width - 1) | ((height - 1) << 14)) >>> 0, 21);
  return buf;
}

function png(width, height) {
  const buf = Buffer.alloc(24);
  buf.writeUInt32BE(0x89504e47, 0);
  buf.writeUInt32BE(width, 16);
  buf.writeUInt32BE(height, 20);
  return buf;
}

function jpeg(width) {
  // SOI, an APP0 segment, then SOF0 with height 600 and the given width
  return Buffer.from([0xff, 0xd8, 0xff, 0xe0, 0x00, 0x04, 0x00, 0x00, 0xff, 0xc0, 0x00, 0x11, 0x08, 0x02, 0x58, width >> 8, width & 0xff, 0x03, 0, 0, 0, 0, 0, 0]);
}

test('imageSize reads WebP, PNG and JPEG sizes', () => {
  assert.deepEqual(imageSize(webpVp8x(1600, 900)), { width: 1600, height: 900 });
  assert.deepEqual(imageSize(webpVp8(1200, 675)), { width: 1200, height: 675 });
  assert.deepEqual(imageSize(webpVp8l(1280, 720)), { width: 1280, height: 720 });
  assert.deepEqual(imageSize(png(800, 600)), { width: 800, height: 600 });
  assert.deepEqual(imageSize(jpeg(1920)), { width: 1920, height: 600 });
  assert.equal(imageSize(Buffer.from('not an image at all, just some text')), null);
});

const robots = (content) => `<meta name="robots" content="${content}">`;

test('robots: articles need max-image-preview:large; noindex pages pass', () => {
  assert.deepEqual(robotsProblems('a', robots('max-image-preview:large'), { article: true }), []);
  assert.deepEqual(robotsProblems('p', robots('noindex'), { article: false }), []);
  assert.equal(robotsProblems('a', robots('noindex'), { article: true }).length, 1);
  assert.equal(robotsProblems('p', robots('index, follow'), { article: false }).length, 1);
  assert.equal(robotsProblems('p', '<title>x</title>', { article: false }).length, 1);
});

function articleHtml({ article = {}, crumbs = true, og = true } = {}) {
  const graph = [
    {
      '@type': 'NewsArticle',
      headline: 'H',
      datePublished: '2026-12-01T00:00:00Z',
      dateModified: '2026-12-01T00:00:00Z',
      author: { '@type': 'Person', name: 'Aman Verma', url: 'https://gamersxpress.com/author/aman-verma/' },
      image: ['https://gamersxpress.com/images/a-16x9.webp'],
      ...article,
    },
  ];
  if (crumbs)
    graph.push({ '@type': 'BreadcrumbList', itemListElement: [{ position: 1 }, { position: 2 }] });
  const ld = `<script type="application/ld+json">${JSON.stringify({ '@context': 'https://schema.org', '@graph': graph })}</script>`;
  const ogTag = og ? '<meta property="og:image" content="https://gamersxpress.com/images/a.webp">' : '';
  return ogTag + ld;
}

test('articleSchemaProblems passes a complete article and splits covers from crops', () => {
  const image = ['https://gamersxpress.com/images/a-16x9.webp', 'https://gamersxpress.com/images/a-1x1.webp'];
  const { problems, covers, crops } = articleSchemaProblems('a', articleHtml({ article: { image } }));
  assert.deepEqual(problems, []);
  assert.deepEqual(covers, ['https://gamersxpress.com/images/a.webp', 'https://gamersxpress.com/images/a-16x9.webp']);
  assert.deepEqual(crops, ['https://gamersxpress.com/images/a-1x1.webp']);
});

test('articleSchemaProblems flags a missing date, author, breadcrumb and og:image', () => {
  assert.match(articleSchemaProblems('a', articleHtml({ article: { dateModified: '' } })).problems[0], /dateModified/);
  assert.match(articleSchemaProblems('a', articleHtml({ article: { author: { '@type': 'Organization', name: 'X' } } })).problems[0], /Person/);
  assert.match(articleSchemaProblems('a', articleHtml({ crumbs: false })).problems[0], /BreadcrumbList/);
  assert.match(articleSchemaProblems('a', articleHtml({ og: false })).problems[0], /og:image/);
  assert.match(articleSchemaProblems('a', '<p>no schema</p>').problems[0], /NewsArticle/);
});

test('imageSizeProblems: covers need 1200 px width, crops need 50,000 pixels', async () => {
  const dist = await mkdtemp(join(tmpdir(), 'seo-article-'));
  await mkdir(join(dist, 'images'));
  await writeFile(join(dist, 'images', 'big.webp'), webpVp8x(1200, 675));
  await writeFile(join(dist, 'images', 'small.webp'), webpVp8x(1199, 675));
  await writeFile(join(dist, 'images', 'square.webp'), webpVp8x(900, 900));
  await writeFile(join(dist, 'images', 'tiny.webp'), webpVp8x(200, 200));
  const problems = await imageSizeProblems(
    'a',
    {
      covers: [
        'https://gamersxpress.com/images/big.webp',
        'https://gamersxpress.com/images/small.webp',
        '/images/gone.webp',
        'https://example.com/x.webp',
      ],
      crops: ['https://gamersxpress.com/images/square.webp', 'https://gamersxpress.com/images/tiny.webp'],
    },
    dist,
  );
  assert.equal(problems.length, 4);
  assert.match(problems[0], /small\.webp is 1199 px wide/);
  assert.match(problems[1], /not in dist/);
  assert.match(problems[2], /not on https:\/\/gamersxpress\.com/);
  assert.match(problems[3], /tiny\.webp is 200x200/);
});
