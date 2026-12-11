"""Execute the actual workflow preparation across two consecutive live snapshots."""
from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from hidden_gems.history.database import HistoryStore
from hidden_gems.history.live_state_guard import (
    LiveStateError, restore_backup, stage_live, verify_state,
)
from hidden_gems.history.state_branch import write_state_manifest
from hidden_gems.models import RepositoryRef


def _append_run(db_path: Path, day: int) -> str:
    moment = datetime(2026, 12, day, 6, 17, tzinfo=timezone.utc)
    run_id = moment.strftime("RUN-%Y%m%dT%H%M%SZ")
    with HistoryStore.open(db_path) as store:
        store.start_run(run_id=run_id, started_at=moment, dry_run=False,
                        config_version="synthetic", score_version="V1",
                        prompt_version="synthetic", budgets={})
        repo = RepositoryRef.from_full_name(f"fixture/repo{day}", day)
        store.upsert_repository(repo, seen_at=moment)
        store.save_notification(day, fingerprint=f"FIRST_DISCOVERY:{day}:V1",
                                notification_type="NEW_DISCOVERY", score=75,
                                notified_at=moment, run_id=run_id)
        store.finish_run(run_id, result="SUCCESS", finished_at=moment)
        assert store.integrity_check()
    write_state_manifest(db_path, run_id=run_id, run_result="SUCCESS", moment=moment)
    return run_id


def _snapshot(directory):
    return {p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in directory.rglob("*") if p.is_file()}


@pytest.fixture
def prepared_cycles(repo_root, tmp_path, monkeypatch):
    workflow = yaml.safe_load(
        (repo_root / ".github/workflows/daily_discovery.yml").read_text()
    )
    step = next(s["run"] for s in workflow["jobs"]["discover"]["steps"]
                if s["name"] == "Prepare state database")
    app = tmp_path / "app"
    app.mkdir()
    shutil.copytree(repo_root / "config", app / "config")
    shutil.copytree(repo_root / "migrations", app / "migrations")
    state = tmp_path / "state"
    state.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cli = bin_dir / "hidden-gems"
    cli.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} -m hidden_gems.cli \"$@\"\n")
    cli.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("PYTHONPATH", str(repo_root / "src") + os.pathsep
                       + os.environ.get("PYTHONPATH", ""))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    def prepare():
        if (app / "state").exists():
            shutil.rmtree(app / "state")
        # This is the real workflow shell fragment, not a second implementation.
        subprocess.run(["bash", "-e", "-c", step], cwd=app, check=True,
                       capture_output=True, text=True)
        return app / "state/history.sqlite3"
    _append_run(state / "history.sqlite3", 7)
    return state, prepare


def test_two_consecutive_live_cycles_preserve_and_restore_history(prepared_cycles, tmp_path):
    state, prepare = prepared_cycles
    original = _snapshot(state)
    first_db = prepare()
    first_run = _append_run(first_db, 8)
    first = stage_live(first_db, state)
    assert first["run_id"] == first_run and first["backup_count"] == 1
    after_first = _snapshot(state)
    second_db = prepare()
    second_run = _append_run(second_db, 9)
    # The unpatched workflow fails here with "referenced backup missing".
    second = stage_live(second_db, state)
    assert second["run_id"] == second_run and second["backup_count"] == 2
    assert verify_state(state, require_live=True) == second
    manifest = json.loads((state / "state_manifest.json").read_text())
    for name, previous in zip(manifest["backups"], (original, after_first)):
        restored = tmp_path / (name + ".restored")
        assert restore_backup(state / "backups" / name, restored) == previous["history.sqlite3"]
    with sqlite3.connect(state / "history.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 3
        assert db.execute("SELECT COUNT(*) FROM notifications").fetchone()[0] == 3


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_copied_backup_damage_still_fails_closed(prepared_cycles, damage):
    state, prepare = prepared_cycles
    first = prepare()
    _append_run(first, 8)
    stage_live(first, state)
    before = _snapshot(state)
    second = prepare()
    _append_run(second, 9)
    archive, = (second.parent / "backups").glob("*.sqlite3.gz")
    if damage == "missing":
        archive.unlink()
    else:
        archive.write_bytes(b"corrupt")
    with pytest.raises((LiveStateError, OSError, EOFError)):
        stage_live(second, state)
    assert _snapshot(state) == before
