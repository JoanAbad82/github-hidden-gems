"""A report covers the observed release/content without inventing notification rows."""
from datetime import datetime, timezone
from dataclasses import replace

import pytest

from hidden_gems.history.database import HistoryStore
from hidden_gems.models import HiddenGemScore, RepositoryRef
from hidden_gems.reporting.fingerprints import (
    first_discovery_fingerprint, major_change_fingerprint, new_release_fingerprint,
)
from hidden_gems.reporting.selector import make_notification_decision

NOW = datetime(2026, 12, 9, 21, 8, 54, tzinfo=timezone.utc)
ID = 147
RUN = "RUN-20261209T210854Z"
HASH = "a" * 64
SCORE = HiddenGemScore(13, 15, 20, 13, 10, 0, 4, 75, "MEDIUM")


@pytest.mark.parametrize("release", [None, 42])
def test_last_report_covers_observed_release_and_content(tmp_path, app_config, release):
    with HistoryStore.open(tmp_path / "history.sqlite3") as store:
        repo = RepositoryRef.from_full_name("fixture/example", ID)
        store.upsert_repository(repo, stars=63, seen_at=NOW)
        trigger = first_discovery_fingerprint(ID, SCORE.score_version)
        store.save_observation(ID, observed_at=NOW, run_id=RUN,
                               relevant_content_hash=HASH, evidence={"latest_release_id": release})
        store.save_notification(ID, fingerprint=trigger, notification_type="NEW_DISCOVERY",
                                score=SCORE.total, notified_at=NOW, run_id=RUN, issue_number=48)
        state = store.notification_state(ID)
        content = major_change_fingerprint(ID, HASH)
        release_fp = new_release_fingerprint(ID, release) if release is not None else None
        assert state.notified_fingerprints == frozenset({trigger})
        assert state.covered_fingerprints == frozenset(
            x for x in (content, release_fp) if x is not None
        )
        kwargs = dict(score=SCORE, stars=63, state=state, config=app_config)
        assert not make_notification_decision(**kwargs, release_fingerprint=release_fp,
                                              content_fingerprint=content).notify
        assert make_notification_decision(**kwargs, release_fingerprint=release_fp,
                                          content_fingerprint=major_change_fingerprint(ID, "b"*64)).notify
        assert make_notification_decision(**kwargs, release_fingerprint=new_release_fingerprint(ID, 43),
                                          content_fingerprint=content).notify
        assert make_notification_decision(score=replace(SCORE, originality=10, total=85),
                                          stars=63, state=state, config=app_config,
                                          release_fingerprint=release_fp, content_fingerprint=content).notify
        assert store.count("notifications") == 1


@pytest.mark.parametrize("observations", [0, 2])
def test_missing_or_ambiguous_baseline_does_not_invent_coverage(tmp_path, observations):
    with HistoryStore.open(tmp_path / "history.sqlite3") as store:
        store.upsert_repository(RepositoryRef.from_full_name("fixture/example", ID), seen_at=NOW)
        for _ in range(observations):
            store.save_observation(ID, observed_at=NOW, run_id=RUN, relevant_content_hash=HASH,
                                   evidence={"latest_release_id": 42})
        store.save_notification(ID, fingerprint=first_discovery_fingerprint(ID, SCORE.score_version),
                                notification_type="NEW_DISCOVERY", score=SCORE.total, notified_at=NOW,
                                run_id=RUN)
        assert not store.notification_state(ID).covered_fingerprints
        assert store.count("notifications") == 1
