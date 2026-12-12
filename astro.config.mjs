import { defineConfig } from 'astro/config';
import tailwindcss from '@tailwindcss/vite';
import sitemap from '@astrojs/sitemap';
import siteFinish from './src/integrations/site-finish.mjs';

export default defineConfig({
  site: 'https://gamersxpress.com',
  output: 'static',
  // Fetch a page in the background when a reader hovers over or focuses its link, so it opens at once.
  // Built into Astro (no extra package); slow connections and data saver fall back to fetching on tap.
  prefetch: { prefetchAll: true, defaultStrategy: 'hover' },
  // siteFinish must follow sitemap(): it adds trailing slashes to internal links and drops noindex pages from the sitemap.
  integrations: [sitemap(), siteFinish()],
  vite: {
    plugins: [tailwindcss()],
  },
});
