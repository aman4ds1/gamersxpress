export const SITE_NAME = 'GamersXpress';

export const SITE_DESCRIPTION =
  'Gaming news, hardware, and esports coverage with sources you can verify.';

export const CONTACT_EMAIL = 'contact@gamersxpress.com';

/** The founder and editor: every article's byline, the NewsArticle author and the /author/aman-verma page. */
export const AUTHOR = {
  name: 'Aman Verma',
  path: '/author/aman-verma',
  jobTitle: 'Founder and Editor',
} as const;

/** The site's official social profiles: linked in the footer and listed as the Organization's sameAs. */
export const SOCIAL_LINKS = [{ name: 'X', url: 'https://x.com/gmrsxpress' }] as const;
