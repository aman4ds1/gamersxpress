// Guard for the nightly audit's self-merge (.claude/skills/gx-nightly-audit): the audit branch may only
// edit wording in existing articles. Run before merging: `node checks/audit-guard.mjs origin/main`.
// Exit 0 = safe to merge; exit 1 prints every problem. Catches what code can see; the skill's own
// rules still forbid added facts that carry no number, link or quotation.
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

export const MIN_BODY_WORDS = 200;
const ARTICLE = /^src\/content\/articles\/[^/]+\.md$/;
// Front-matter lines the audit may change: updatedDate, and the hero picture's alt and credit.
const MAY_CHANGE = /^(updatedDate:|  alt:|  credit:)/;

function split(text) {
  const match = text.replace(/\r\n/g, '\n').match(/^---\n([\s\S]*?)\n---\n?([\s\S]*)$/);
  return match ? { front: match[1].split('\n'), body: match[2] } : { front: null, body: text };
}

const numbers = (text) => new Set(text.match(/\d+(?:[.,]\d+)*/g) ?? []);
const links = (text) => new Set([...text.matchAll(/\]\(([^)\s]+)/g)].map((m) => m[1]));
const quotes = (text) => new Set([...text.matchAll(/["“]([^"”\n]{3,})["”]/g)].map((m) => m[1].trim()));
const words = (text) => text.split(/\s+/).filter((w) => /\w/.test(w)).length;

/** Problems with one audit change: `{status, path, before, after}` (status as git's --name-status). */
export function changeProblems({ status, path, before = '', after = '' }) {
  if (!ARTICLE.test(path)) return [`${path}: only files in src/content/articles/ may change`];
  if (status !== 'M') return [`${path}: an article may only be modified, never added, deleted or renamed (${status})`];
  const old = split(before);
  const now = split(after);
  if (!old.front || !now.front) return [`${path}: front matter is missing or broken`];
  const problems = [];
  const fixed = (lines) => lines.filter((line) => !MAY_CHANGE.test(line)).join('\n');
  if (fixed(old.front) !== fixed(now.front)) {
    problems.push(`${path}: front matter changed outside updatedDate, hero alt and hero credit`);
  }
  if (!now.front.some((line) => line.startsWith('updatedDate:'))) problems.push(`${path}: updatedDate is not set`);
  for (const [what, read] of [['number', numbers], ['link', links], ['quotation', quotes]]) {
    const had = read(old.body);
    for (const item of read(now.body)) if (!had.has(item)) problems.push(`${path}: adds a ${what}: ${item}`);
  }
  const count = words(now.body);
  if (count < MIN_BODY_WORDS) problems.push(`${path}: body is ${count} words, under ${MIN_BODY_WORDS}`);
  return problems;
}

function git(...args) {
  return execFileSync('git', args, { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
}

/** Every problem on HEAD compared with `base` (the merge base of the two). */
export function branchProblems(base) {
  const lines = git('diff', '--name-status', '-M', `${base}...HEAD`).split('\n').filter(Boolean);
  if (!lines.length) return ['the branch changes nothing'];
  const mergeBase = git('merge-base', base, 'HEAD').trim();
  return lines.flatMap((line) => {
    const [status, ...paths] = line.split('\t');
    const path = paths.at(-1);
    if (status[0] !== 'M') return changeProblems({ status: status[0], path });
    return changeProblems({
      status: 'M',
      path,
      before: git('show', `${mergeBase}:${path}`),
      after: git('show', `HEAD:${path}`),
    });
  });
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const base = process.argv[2] ?? 'origin/main';
  const problems = branchProblems(base);
  if (problems.length) {
    console.error(`audit-guard: NOT safe to merge (${problems.length} problem(s)):`);
    for (const problem of problems) console.error(`- ${problem}`);
    process.exit(1);
  }
  console.log('audit-guard: OK, wording-only changes to existing articles');
}
