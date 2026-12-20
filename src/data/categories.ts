export const CATEGORIES = [
  'gaming-news',
  'pc',
  'playstation',
  'xbox',
  'nintendo',
  'hardware',
  'tech',
  'esports',
] as const;

export type Category = (typeof CATEGORIES)[number];

/**
 * The main nav lists a category only once it has this many stories (owner, 2026-12-20), so a reader is never sent to
 * a nearly empty page. The category page itself is still built and reachable by its URL.
 */
export const MIN_NAV_ARTICLES = 3;

export const CATEGORY_LABELS: Record<Category, string> = {
  'gaming-news': 'Gaming News',
  pc: 'PC',
  playstation: 'PlayStation',
  xbox: 'Xbox',
  nintendo: 'Nintendo',
  hardware: 'Hardware',
  tech: 'Tech',
  esports: 'Esports',
};

/**
 * Tag color per category (white text on it passes 4.5:1 in both themes). The pipeline draws the placeholder pictures
 * in these same colours (pipeline/default_images.py, checked by pipeline/test_default_images.py), so a change here
 * needs those pictures regenerated too.
 */
export const CATEGORY_COLORS: Record<Category, string> = {
  'gaming-news': '#B45309',
  pc: '#6D28D9',
  playstation: '#0057B8',
  xbox: '#107C10',
  nintendo: '#C8102E',
  hardware: '#0E7490',
  tech: '#4338CA',
  esports: '#BE185D',
};

/** The inline style for a category tag (.gx-chip): its color, with white text. */
export const chipStyle = (category: Category) => `--chip:${CATEGORY_COLORS[category]};--chip-ink:#FFFFFF`;

/**
 * The topics that put a story on a platform's page as well as its own category's. Most stories are filed as Gaming
 * News, so the nav's platform pages would stay nearly empty without this: a multi-platform game shows on each of
 * its platforms. Compared by slug (src/data/entities.ts), so "Xbox Series X|S" and "xbox-series-x-s" are the same.
 */
export const PLATFORM_TOPICS: Partial<Record<Category, readonly string[]>> = {
  pc: ['PC', 'Steam', 'Steam Deck', 'Windows'],
  playstation: ['PlayStation', 'PlayStation 5', 'PS5', 'PlayStation 4', 'PS4', 'PlayStation Plus', 'PS Plus', 'PlayStation Portal'],
  xbox: ['Xbox', 'Xbox Series X', 'Xbox Series S', 'Xbox Series X|S', 'Xbox One', 'Xbox Game Pass', 'Game Pass', 'Xbox Cloud', 'Xbox Cloud Gaming'],
  nintendo: ['Nintendo', 'Nintendo Switch', 'Nintendo Switch 2', 'Switch 2'],
};
