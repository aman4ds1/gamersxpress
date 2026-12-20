"""Tests for archive_run.py (local only: pipeline/fixtures/benchmark/ is gitignored).

Run from the repository root: python -m pytest -q pipeline/fixtures/benchmark/test_archive_run.py
"""
import importlib.util
import json
import pathlib
import subprocess

import pytest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("archive_run", HERE / "archive_run.py")
archive_run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(archive_run)


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_run, "ROOT", tmp_path / "raw")
    monkeypatch.setattr(archive_run, "MANIFEST", tmp_path / "MANIFEST.json")
    (tmp_path / "raw").mkdir()
    return tmp_path


def fake_download(missing: set[str]):
    """gh run download: fails for runs in ``missing``, else writes a minimal artifact."""
    def run(args, capture_output=True, check=False, cwd=None, **kwargs):
        if args[:3] == ["gh", "run", "download"]:
            run_id, dest = args[3], pathlib.Path(args[5])
            if run_id in missing:
                if check:
                    raise subprocess.CalledProcessError(1, args)
                return subprocess.CompletedProcess(args, 1, b"", b"no valid artifacts found to download\n")
            reports = dest / f"run-{run_id}" / "data" / "reports"
            reports.mkdir(parents=True)
            (reports / "last-run.json").write_text(json.dumps({"status": "nothing"}), encoding="utf-8")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")
    return run


def test_a_run_without_an_artifact_is_skipped_not_fatal(sandbox, monkeypatch, capsys):
    monkeypatch.setattr(archive_run.subprocess, "run", fake_download({"111"}))
    assert archive_run.archive("111", {"runs": []}) is False
    assert "no artifact to download (no valid artifacts found to download); skipped" in capsys.readouterr().out
    assert not (sandbox / "raw" / "run-111").exists()


def test_new_keeps_going_past_a_run_without_an_artifact(sandbox, monkeypatch, capsys):
    calls = []

    def archive(run_id, manifest):
        calls.append(run_id)
        return run_id != "12"

    monkeypatch.setattr(archive_run, "archive", archive)
    monkeypatch.setattr(archive_run, "git", lambda *a, **k: None)
    monkeypatch.setattr(archive_run, "load_manifest", lambda: {"runs": [{"run_id": 10}]})
    runs = [{"databaseId": n, "status": "completed"} for n in (11, 12, 13)]
    monkeypatch.setattr(archive_run, "gh", lambda *a: json.dumps(runs))
    monkeypatch.setattr(archive_run.sys, "argv", ["archive_run.py", "new"])
    archive_run.main()
    assert calls == ["11", "12", "13"]
    assert "archived 2, skipped 1" in capsys.readouterr().out


def test_an_artifact_without_last_run_is_skipped(sandbox, monkeypatch, capsys):
    def run(args, capture_output=True, check=False, cwd=None, **kwargs):
        if args[:3] == ["gh", "run", "download"]:
            (pathlib.Path(args[5]) / "run-222" / "data").mkdir(parents=True)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(archive_run.subprocess, "run", run)
    assert archive_run.archive("222", {"runs": []}) is False
    assert "has no data/reports/last-run.json" in capsys.readouterr().out
    assert not (sandbox / "raw" / "run-222").exists()


def test_an_archived_run_is_not_downloaded_again(sandbox, monkeypatch, capsys):
    (sandbox / "raw" / "run-333").mkdir()
    monkeypatch.setattr(archive_run.subprocess, "run", lambda *a, **k: pytest.fail("downloaded again"))
    assert archive_run.archive("333", {"runs": []}) is False
    assert "already archived" in capsys.readouterr().out
