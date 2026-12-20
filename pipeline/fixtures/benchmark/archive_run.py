"""Archive pipeline runs into pipeline/fixtures/benchmark/raw, tagged with the rules version they ran under.

Usage (from the repository root, with the project venv):
    .venv/Scripts/python -I pipeline/fixtures/benchmark/archive_run.py new        # every run not yet archived
    .venv/Scripts/python -I pipeline/fixtures/benchmark/archive_run.py <run_id>   # one run
    .venv/Scripts/python -I pipeline/fixtures/benchmark/archive_run.py backfill   # tag already-archived runs

Same process as the earlier archiver: the GitHub artifact is copied unchanged, metadata.json is added
beside it, every file is checksummed into MANIFEST.json, and a published article is copied from git
under published/. New: the run's rules version, decided by the commit it ran on (RULES below), and the
publish commit and breaker reset are found automatically.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

sys.stdout.reconfigure(encoding="utf-8")
REPO = pathlib.Path(__file__).resolve().parents[3]
BENCH = pathlib.Path(__file__).resolve().parent
ROOT = BENCH / "raw"
MANIFEST = BENCH / "MANIFEST.json"

#: Rules versions, oldest first. A run belongs to the newest version whose first commit is an
#: ancestor of (or equal to) the commit it ran on. "transition" covers the fixes pushed one by one on
#: 2026-11-28 between v1 and v2: those runs had some of the new rules and not others.
RULES = [
    ("rules-v1", None, "Publishing logic as of 2169183 (2026-11-26), unchanged since the benchmark began."),
    ("transition", "6bb4e28", "Partial: gate, entity, linker and retry fixes of 2026-11-28 arriving one by one."),
    ("rules-v2", "5deba17", "6bb4e28..5deba17: offer dates, title entities, linker, 3-attempt retry limit, "
                            "optional commentary sections, delete-after-repair."),
    ("rules-v2.1", "b1145e7", "v2 plus: gates read reader text (link addresses ignored); a full/complete word is repairable."),
    ("rules-v2.2", "ba820a8", "v2.1 plus: a studio in data/entities.json speaks when its source shows it announcing (confirmation)."),
    ("rules-v2.3", "c2cd427", "v2.2 plus: official title-only pages count toward the source floor; participle cues; "
                              "a reporter and the outlet a source names as employer are one origin."),
    ("rules-v3", "c3fd564", "v2.3 plus: Claude Haiku is the writer (Gemini backup, gpt-oss no longer writes)."),
    ("rules-v3.1", "f9d3f8e", "v3 plus: quotes credited from their own paragraph or the sentence introducing them; reflects/recalls cues."),
    ("rules-v3.2", "34fa8b1", "v3.1 plus: item age from published at each run (stale pool items dropped; recency scored on real age)."),
    ("rules-v3.3", "f4668b3", "v3.2 plus: repair check pairs each rewritten sentence with the one it replaces (neighbouring rewrites)."),
    ("rules-v3.4", "7bd2aca", "v3.3 plus: /blog URLs credited to their outlet; a full name in the title still speaks when its source cues it."),
    ("rules-v3.5", "9397172", "v3.4 plus: Embark alias; dev/devs coreference; canonical org wins over its alias."),
    ("rules-v3.6", "0fb371a", "v3.5 plus: repair check keeps a speaker named before a role appositive."),
    ("rules-v3.7", "fa25d4e", "v3.6 plus: repetitive sentence openers are gate-repairable."),
    ("rules-v3.8", "f292f5f", "v3.7 plus: official trailer images (publisher YouTube thumbnails)."),
    ("rules-v3.9", "77f93ec", "v3.8 plus: repair check ignores a name inside a relative clause (\"who prefer PvP said\")."),
    ("rules-v3.10", "11175c0", "v3.9 plus: esports sources (Valve CS2/Dota 2, HLTV, Dexerto Esports), esports event words, single-source fallback for esports after 12 quiet hours."),
    ("rules-v3.11", "9f3770c", "v3.10 plus: editor pass (copy-edit after the writer, before the verifier)."),
    ("rules-v3.12", "a68e32f", "v3.11 plus: repair rewrite paired with its own original; entity support check ignores possessives."),
]


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=check)


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], capture_output=True, check=True, cwd=REPO).stdout.decode("utf-8")


def rules_version(commit: str) -> str:
    version = RULES[0][0]
    for name, first, _note in RULES[1:]:
        if git("merge-base", "--is-ancestor", first, commit, check=False).returncode == 0:
            version = name
    return version


def sha(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_manifest() -> dict:
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    manifest["rules_versions"] = [
        {"version": name, "from_commit": first, "note": note} for name, first, note in RULES
    ]
    return manifest


def save_manifest(manifest: dict) -> None:
    MANIFEST.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


EXPECT = {
    "draft (article.md)": "drafts/*/article.md", "original draft": "drafts/*/original.md",
    "repaired draft": "drafts/*/repaired.md", "facts sheet": "data/facts/*.json",
    "verify report": "data/reports/verify-*.json", "run report": "data/reports/last-run.json",
    "candidates report": "data/reports/candidates-*.json",
}


def archive(run_id: str, manifest: dict) -> bool:
    """Archive one run; False when it was skipped. A run with no artifact never stops the others.

    2026-12-20: a manual run with no artifact (47416402735) made ``gh run download`` fail, which ended
    ``new`` at the first such run, and artifacts expire after 7 days, so the runs after it were lost.
    """
    run = ROOT / f"run-{run_id}"
    if run.exists():
        print(f"{run_id}: already archived, skipped")
        return False
    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run(["gh", "run", "download", run_id, "-D", tmp], capture_output=True, cwd=REPO)
        if result.returncode != 0:
            reason = (result.stderr or b"").decode(errors="replace").strip().splitlines()
            print(f"{run_id}: no artifact to download ({reason[-1] if reason else 'gh exit ' + str(result.returncode)}); skipped")
            return False
        sources = [pathlib.Path(p) for p in glob.glob(os.path.join(tmp, "*")) if os.path.isdir(p)]
        if len(sources) != 1:
            print(f"{run_id}: expected one artifact, found {len(sources)}; skipped")
            return False
        src = sources[0]
        if not (src / "data/reports/last-run.json").is_file():
            print(f"{run_id}: artifact has no data/reports/last-run.json; skipped")
            return False
        info = json.loads(gh("run", "view", run_id, "--json", "url,createdAt,event,headSha,jobs"))
        shutil.copytree(src, run)
        last_run = json.loads((run / "data/reports/last-run.json").read_text(encoding="utf-8"))
        present = {key: bool(list(run.glob(pattern))) for key, pattern in EXPECT.items()}

        published = []
        publish_commit = None
        slug = last_run.get("slug")
        if last_run.get("status") == "completed" and slug:
            log = git("log", "origin/main", "--format=%h", "-1", "--", f"src/content/articles/{slug}.md").stdout
            publish_commit = log.decode().strip() or None
        if publish_commit:
            for rel in (f"src/content/articles/{slug}.md", f"public/covers/{slug}.webp", f"public/images/{slug}.webp"):
                shown = git("show", f"{publish_commit}:{rel}", check=False)
                if shown.returncode != 0:
                    continue
                out = run / "published" / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(shown.stdout)
                published.append({"path": f"published/{rel}", "from": f"git {publish_commit}:{rel}"})

        files, mismatches = [], []
        for path in sorted(p for p in run.rglob("*") if p.is_file() and p.name != "metadata.json"):
            rel = path.relative_to(run).as_posix()
            digest = sha(path)
            if not rel.startswith("published/"):
                original = src / rel
                if not original.is_file() or sha(original) != digest:
                    mismatches.append(rel)
            files.append({"path": rel, "bytes": path.stat().st_size, "sha256": digest})

    title = None
    for report in glob.glob(str(run / "data/reports/candidates-*.json")):
        selected = [c for c in json.load(open(report, encoding="utf-8")).get("candidates", []) if c.get("outcome") == "selected"]
        if selected:
            title = selected[0].get("title")
    reset = any(
        step.get("name") == "Close the circuit breaker" and step.get("conclusion") == "success"
        for job in info.get("jobs") or [] for step in job.get("steps") or []
    )
    commit = info["headSha"][:7]
    version = rules_version(info["headSha"])
    meta = {
        "_note": "Added by the archiver; not part of the run artifact. Files under published/ come from git, not the artifact.",
        "run_id": int(run_id), "url": info["url"], "created_at": info["createdAt"], "event": info["event"],
        "commit": commit, "rules_version": version,
        "status": last_run.get("status"), "mode": last_run.get("mode"), "error": last_run.get("error"),
        "slug": slug, "story_title": title, "manual_topic": last_run.get("manual_topic"),
        "writer": (last_run.get("writer") or {}).get("model"), "verifier": (last_run.get("verifier") or {}).get("model"),
        "breaker_after": (last_run.get("breaker") or {}).get("consecutive_failures"),
        "breaker_reset_in_this_run": reset,
        "publish_commit": publish_commit, "published_files": published,
        "files_present": present, "files_missing": [key for key, ok in present.items() if not ok],
    }
    (run / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    manifest["runs"].append({
        "run_id": int(run_id), "folder": run.name, "rules_version": version, "commit": commit,
        "files": files, "copy_mismatches": mismatches, "files_missing": meta["files_missing"],
    })
    save_manifest(manifest)
    print(f"{run_id} {info['createdAt']} {commit} {version}: {meta['status']} {slug or ''} "
          f"| files {len(files)}, mismatches {len(mismatches)}, published {len(published)}")
    return True


def backfill(manifest: dict) -> None:
    """Tag runs archived before rules versions existed; their artifact files are not touched."""
    for entry in manifest["runs"]:
        meta_path = ROOT / entry["folder"] / "metadata.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        commit = meta["commit"]
        version = rules_version(commit)
        if meta.get("rules_version") != version:
            meta["rules_version"] = version
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        entry["rules_version"], entry["commit"] = version, commit
    save_manifest(manifest)
    print("tagged", len(manifest["runs"]), "archived runs:",
          {v: sum(1 for e in manifest["runs"] if e["rules_version"] == v) for v, _f, _n in RULES})


def main() -> None:
    target = sys.argv[1] if len(sys.argv) > 1 else "new"
    git("fetch", "-q", "origin", "main")
    manifest = load_manifest()
    if target == "backfill":
        backfill(manifest)
    elif target == "new":
        archived = {int(entry["run_id"]) for entry in manifest["runs"]}
        last = max(archived)
        runs = json.loads(gh("run", "list", "--workflow", "pipeline.yml", "-L", "300",
                             "--json", "databaseId,status"))
        pending = sorted(r["databaseId"] for r in runs
                         if r["databaseId"] > last and r["status"] == "completed" and r["databaseId"] not in archived)
        print(f"{len(pending)} new run(s) after {last}")
        done = sum(1 for run_id in pending if archive(str(run_id), manifest))
        print(f"archived {done}, skipped {len(pending) - done}")
    else:
        archive(target, manifest)


if __name__ == "__main__":
    main()
