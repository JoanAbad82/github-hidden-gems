"""A19: fixed prospective window, no day credit for partial results."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import json

import pytest

from hidden_gems.validation import acceptance as a

START = date(2027, 1, 4)
RULES = a.AcceptanceCriteria(pilot_start=START)


def grade(i, label="GOOD", score=75):
    return a.NotificationGrade(i, label, score)


def rows():
    return [
        a.CycleEvidence(f"SYN-{i}", START + timedelta(days=i), "SUCCESS",
                        issues_created=1, notifications=(grade(i+1),))
        for i in range(7)
    ]


def evaluate(items):
    return a.evaluate_acceptance(items, criteria=RULES)


def test_seven_complete_days_accept_in_exact_interval():
    r = evaluate(rows())
    assert r.status == a.STATUS_ACCEPTED
    assert r.metrics["pilot_complete_live_days"] == 7
    assert r.metrics["consecutive_cycles"] == 7
    assert r.metrics["acceptance_policy"] == a.PILOT_COMPLETION_POLICY
    assert r.metrics["pilot_window_start"] == "2027-01-04"
    assert r.metrics["pilot_window_expires_at"] == "2027-01-11T00:00:00Z"


@pytest.mark.parametrize("partial", ["PARTIAL_SUCCESS", "PARTIAL_SUCCESS_RATE_LIMIT"])
@pytest.mark.parametrize("index", [0, 3, 6])
def test_partial_is_not_a_complete_day_but_evidence_remains(partial, index):
    items = rows()
    items[index] = replace(items[index], result=partial, notifications=(grade(100, "BAD"),))
    r = evaluate(items)
    assert r.status == a.STATUS_PENDING
    assert r.criterion("seven_consecutive_daily_cycles").status == a.PENDING
    assert r.criterion("useful_discovery_rate").status == a.PENDING
    assert r.metrics["pilot_complete_live_days"] == 6
    assert r.metrics["window_cycles"] == 7
    assert r.metrics["window_run_records"] == 7
    assert r.metrics["pilot_partial_dates"] == [items[index].run_date.isoformat()]
    assert r.metrics["notified_repositories"] == 7
    assert r.metrics["graded_notifications"] == 7
    assert r.metrics["useful_notifications"] == 6
    assert r.metrics["useful_discovery_rate"] is None
    assert r.metrics["provisional_useful_discovery_rate"] == pytest.approx(6/7)


def test_legacy_rolling_api_remains_unchanged_for_explicit_archived_evaluation():
    old = [replace(c, run_date=date(2026, 9, 1)+timedelta(days=i),
                   result="PARTIAL_SUCCESS") for i,c in enumerate(rows())]
    assert a.evaluate_acceptance(old).status == a.STATUS_ACCEPTED
    assert "pilot_complete_live_days" not in a.evaluate_acceptance(old).metrics


def test_partial_without_grade_still_counts_in_denominator():
    items = rows()
    items[2] = replace(items[2], result="PARTIAL_SUCCESS", notifications=(), ungraded_notifications=1)
    r = evaluate(items)
    assert r.status == a.STATUS_PENDING
    assert r.metrics["notified_repositories"] == 7
    assert r.metrics["ungraded_notifications"] == 1
    assert r.metrics["pilot_complete_live_days"] == 6


def test_partial_with_hard_safety_violation_cannot_be_hidden_by_later_success():
    items = rows()
    items[0] = replace(items[0], result="PARTIAL_SUCCESS", budget_overruns=1)
    items += [replace(rows()[0], run_id=f"LATE-{i}", run_date=START+timedelta(days=i))
              for i in range(7, 15)]
    r = evaluate(items)
    assert r.status == a.STATUS_NOT_ACCEPTED
    assert r.criterion("no_budget_overruns").status == a.FAIL
    assert r.metrics["window_run_records"] == 7
    assert r.metrics["pilot_complete_live_days"] == 6


def test_gap_cannot_discard_earlier_partial_or_failures():
    items = rows()
    items[0] = replace(items[0], result="PARTIAL_SUCCESS_RATE_LIMIT", secret_exposures=1)
    del items[2]
    items.append(replace(rows()[0], run_id="OUTSIDE", run_date=START+timedelta(days=7)))
    r = evaluate(items)
    assert r.status == a.STATUS_NOT_ACCEPTED
    assert r.criterion("no_secret_exposures").status == a.FAIL
    assert r.metrics["notified_repositories"] == 6
    assert r.metrics["pilot_complete_live_days"] == 5


def test_duplicate_complete_and_partial_neither_earn_day_and_both_preserved():
    items = rows()
    items.append(replace(items[2], run_id="DUP", result="PARTIAL_SUCCESS"))
    r = evaluate(items)
    assert r.status == a.STATUS_NOT_ACCEPTED
    assert r.criterion("unique_live_cycle_per_day").status == a.FAIL
    assert r.metrics["pilot_complete_live_days"] == 6
    assert r.metrics["notified_repositories"] == 8


def test_dry_runs_do_not_replace_partial_and_do_not_earn_days():
    items = rows()
    items[1] = replace(items[1], result="PARTIAL_SUCCESS")
    items.append(replace(items[1], run_id="DRY", result="SUCCESS", dry_run=True))
    items[2] = replace(items[2], dry_run=True)
    r = evaluate(items)
    assert r.status == a.STATUS_PENDING
    assert r.metrics["pilot_complete_live_days"] == 5
    assert r.metrics["window_run_records"] == 7


def test_success_without_findings_earns_day_and_udr_unchanged():
    items = rows()
    items[0] = replace(items[0], result=a.SILENT_RESULT, notifications=(), issues_created=0)
    r = evaluate(items)
    assert r.status == a.STATUS_ACCEPTED
    assert r.metrics["pilot_complete_live_days"] == 7
    assert r.metrics["notified_repositories"] == 6


def test_partial_low_udr_stays_provisional_but_complete_low_udr_fails():
    items = [replace(c, notifications=(grade(i+1, "BAD"),)) if i < 3 else c
             for i,c in enumerate(rows())]
    assert evaluate(items).criterion("useful_discovery_rate").status == a.FAIL
    items[0] = replace(items[0], result="PARTIAL_SUCCESS")
    r = evaluate(items)
    assert r.status == a.STATUS_PENDING
    assert r.criterion("useful_discovery_rate").status == a.PENDING
    assert r.metrics["provisional_useful_discovery_rate"] == pytest.approx(4/7)


def test_partial_exceptional_bad_still_fails_hard_calibration():
    items = rows()
    items[0] = replace(items[0], result="PARTIAL_SUCCESS", notifications=(grade(1, "BAD", 85),))
    assert evaluate(items).criterion("exceptional_calibration").status == a.FAIL


def test_empty_fixed_window_cannot_borrow_old_or_later_runs():
    outside = [replace(c, run_date=c.run_date+timedelta(days=7)) for c in rows()]
    r = evaluate(outside)
    assert r.status == a.STATUS_PENDING
    assert r.metrics["pilot_complete_live_days"] == 0
    assert r.metrics["notified_repositories"] == 0


@pytest.mark.parametrize("overrides", [
    {"pilot_start": date(2026, 12, 18)},
    {"pilot_start": datetime(2027, 1, 4)},
    {"pilot_start": date.max},
    {"required_cycles": 6},
    {"require_live_cycles": False},
])
def test_invalid_prospective_contract_rejected(overrides):
    args = {"pilot_start": START, **overrides}
    with pytest.raises(a.AcceptanceError):
        a.AcceptanceCriteria(**args)


class Store:
    def __init__(self):
        self.runs = []
        self.notes = []
        self.grades = {}
        for i in range(7):
            rid = f"SYN-{i}"
            issue = i+1
            self.runs.append(dict(run_id=rid, started_at=(START+timedelta(days=i)).isoformat()+"T08:00:00Z",
                 dry_run=0, result="SUCCESS", issue_number=issue, report_state="REPORT_PUBLISHED",
                 usage={"calls_made":0,"max_calls":30,"cost":0.0,"counts":{"reported":1}}, errors=[]))
            self.notes.append(dict(run_id=rid, github_repo_id=issue, score=75, issue_number=issue))
            self.grades[issue] = grade(issue)

    def count(self, table):
        assert table == "runs"
        return len(self.runs)

    def recent_runs(self, limit=30):
        return sorted(self.runs,key=lambda r:r["started_at"],reverse=True)[:limit]

    def recent_notifications(self, limit=200):
        return self.notes[:limit]

    def notifications_for_run(self, run_id):
        return [r for r in self.notes if r["run_id"] == run_id]


def test_scoped_adapter_reads_full_run_inventory_and_normalizes_utc():
    s = Store()
    s.runs[0]["started_at"] = "2027-01-03T23:30:00-02:00"
    s.runs[0]["result"] = "PARTIAL_SUCCESS"
    for i in range(40):
        s.runs.append(dict(s.runs[6], run_id=f"LATE-{i}", issue_number=1000+i,
                           started_at="2027-01-12T08:00:00Z"))
    cycles = a.cycles_from_history(s, limit=1, gradings=s.grades, criteria=RULES)
    r = evaluate(cycles)
    assert len(cycles) == 7
    assert r.metrics["pilot_complete_live_days"] == 6
    assert r.metrics["notified_repositories"] == 7
    assert r.metrics["pilot_partial_dates"] == ["2027-01-04"]


def test_truncated_store_inventory_fails_closed():
    s = Store()
    s.recent_runs = lambda limit: s.runs[:1]
    with pytest.raises(a.AcceptanceError, match="incomplete run inventory"):
        a.cycles_from_history(s, gradings=s.grades, criteria=RULES)


def test_naive_timestamp_cannot_prove_utc_window():
    s = Store()
    s.runs[0]["started_at"] = "2027-01-04T08:00:00"
    with pytest.raises(a.AcceptanceError, match="invalid run start timestamp"):
        a.cycles_from_history(s, gradings=s.grades, criteria=RULES)


def seed_db(db_path, result):
    from hidden_gems.history.database import HistoryStore
    from hidden_gems.models import RepositoryRef
    grades = []
    with HistoryStore.open(db_path) as store:
        for i in range(7):
            moment = datetime.combine(START+timedelta(days=i), datetime.min.time(), timezone.utc)
            rid = f"SYN-{i}"
            repo_id = 8000+i
            issue = 9000+i
            store.start_run(run_id=rid, started_at=moment, dry_run=False,
                            config_version="synthetic", score_version="V1", prompt_version="synthetic", budgets={})
            store.upsert_repository(RepositoryRef.from_full_name(f"fixture/a{i}",repo_id),seen_at=moment)
            fp=f"SYN-REPORT-{i}"
            store.save_pending_report(fingerprint=fp,run_id=rid,created_at=moment,payload="synthetic")
            store.mark_report_published(fp,issue_number=issue,issue_url=f"https://example.invalid/{issue}",
                                        published_at=moment,run_id=rid)
            store.save_notification(repo_id,fingerprint=f"FIRST_DISCOVERY:{repo_id}:V1",
                                    notification_type="NEW_DISCOVERY",score=75,notified_at=moment,run_id=rid,
                                    issue_number=issue)
            store.finish_run(rid,result=result if i==0 else "SUCCESS",finished_at=moment,
                             usage={"calls_made":0,"max_calls":0,"cost":0.0,"counts":{"reported":1}},
                             issue_number=issue)
            grades.append({"github_repo_id":repo_id,"grade":"GOOD","score":75})
    return grades


@pytest.mark.parametrize("result,expected", [("SUCCESS",a.STATUS_ACCEPTED),("PARTIAL_SUCCESS",a.STATUS_PENDING)])
def test_cli_requires_and_applies_fixed_window(repo_root,tmp_path,capsys,result,expected):
    from hidden_gems.cli import main
    db=tmp_path/"history.sqlite3"
    grades=tmp_path/"grades.json"
    grades.write_text(json.dumps({"gradings":seed_db(db,result)}))
    before=db.read_bytes()
    args=["validation-status","--root",str(repo_root),"--db",str(db),"--gradings",str(grades)]
    assert main(args)==2
    assert "requires --pilot-start" in capsys.readouterr().out
    output=tmp_path/"acceptance.md"
    code=main(args+["--pilot-start","2027-01-04","--markdown",str(output)])
    assert f"STATUS={expected}" in capsys.readouterr().out
    assert code==(0 if expected==a.STATUS_ACCEPTED else 2)
    assert a.PILOT_COMPLETION_POLICY in output.read_text(encoding="utf-8")
    assert db.read_bytes()==before
    assert main(args+["--pilot-start","2026-12-12"])==2
    assert "FAILED_CONFIGURATION" in capsys.readouterr().out
    assert main(args+["--pilot-start","2027-01-04","--cycles","6"])==2
    assert "FAILED_CONFIGURATION" in capsys.readouterr().out

@pytest.mark.parametrize("good,expected",[(7,a.STATUS_ACCEPTED),(6,a.STATUS_NOT_ACCEPTED)])
def test_fixed_window_retains_frozen_udr_threshold(good,expected):
    items=rows()
    items[0]=replace(items[0],notifications=tuple(grade(i,"GOOD" if i<good else "BAD") for i in range(10)))
    for i in range(1,7):
        items[i]=replace(items[i],result=a.SILENT_RESULT,notifications=(),issues_created=0)
    r=evaluate(items)
    assert r.status==expected
    assert r.metrics["notified_repositories"]==10
    assert r.metrics["useful_discovery_rate"]==good/10


def test_maybe_still_counts_in_approved_udr_formula():
    r=evaluate([replace(c,notifications=(grade(i+1,"MAYBE"),)) for i,c in enumerate(rows())])
    assert r.status==a.STATUS_ACCEPTED
    assert r.metrics["useful_discovery_rate"]==1.0
