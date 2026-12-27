"""Regression cases for evidence completeness; synthetic, no external effects."""
from dataclasses import replace
from datetime import date, timedelta
import pytest
from hidden_gems.validation import acceptance as a

START = date(2027, 1, 4)

def grade(i, label="GOOD"):
    return a.NotificationGrade(i, label, 75)

def cycles():
    return [a.CycleEvidence(f"SYN-{i}", START + timedelta(days=i), "SUCCESS",
                            issues_created=1, notifications=(grade(i+1),)) for i in range(7)]

def test_total_keeps_ungraded_and_rate_is_explicitly_provisional():
    rows=cycles()
    rows[0]=replace(rows[0],notifications=(),ungraded_notifications=1)
    report=a.evaluate_acceptance(rows)
    assert report.status==a.STATUS_PENDING
    assert report.metrics["notified_repositories"]==7
    assert report.metrics["graded_notifications"]==6
    assert report.metrics["ungraded_notifications"]==1
    assert report.metrics["useful_discovery_rate"] is None
    assert report.metrics["provisional_useful_discovery_rate"]==1.0

def test_all_maybe_and_partial_success_policy_preserved_for_complete_evidence():
    rows=[replace(row,result="PARTIAL_SUCCESS",notifications=(grade(i+1,"MAYBE"),)) for i,row in enumerate(cycles())]
    assert a.evaluate_acceptance(rows).status==a.STATUS_ACCEPTED

@pytest.mark.parametrize("evidence",[
    {"issues_created":1},
    {"notifications":(grade(99),)},
    {"ungraded_notifications":1},
    {"stage_counts":{"reported":1}},
])
def test_silent_cycle_cannot_contain_publication_or_findings(evidence):
    rows=cycles()
    rows[0]=a.CycleEvidence("SYN-silent",START,a.SILENT_RESULT,**evidence)
    assert a.evaluate_acceptance(rows).criterion("silent_day_behaviour").status==a.FAIL

class MemoryStore:
    def __init__(self):
        self.rows=[];self.notes=[];self.grades={}
        for i in range(7):
            rid=f"SYN-{i}";issue=i+1
            self.rows.append(dict(run_id=rid,started_at=(START+timedelta(days=i)).isoformat()+"T08:00:00Z",
                dry_run=0,result="SUCCESS",issue_number=issue,report_state="REPORT_PUBLISHED",
                usage={"calls_made":0,"max_calls":30,"cost":0.0,"counts":{"reported":1}},errors=[]))
            self.notes.append(dict(run_id=rid,github_repo_id=issue,score=75,issue_number=issue))
            self.grades[issue]=grade(issue)
    def recent_runs(self,limit=30):return self.rows[:limit]
    def recent_notifications(self,limit=200):return self.notes[:limit]
    def notifications_for_run(self,run_id):return [n for n in self.notes if n["run_id"]==run_id]
    def evaluate(self):return a.evaluate_acceptance(a.cycles_from_history(self,gradings=self.grades))

def test_complete_raw_history_still_accepts():
    assert MemoryStore().evaluate().status==a.STATUS_ACCEPTED

def test_raw_history_count_mismatch_blocks_acceptance_and_definitive_udr():
    store=MemoryStore();store.rows[0]["usage"]["counts"]["reported"]=2
    r=store.evaluate()
    assert r.criterion("notification_evidence").status==a.FAIL
    assert r.metrics["useful_discovery_rate"] is None
    assert not r.metrics["notification_denominator_verified"]

def test_missing_counter_is_pending_not_zero():
    store=MemoryStore();del store.rows[0]["usage"]["counts"]
    assert store.evaluate().criterion("notification_evidence").status==a.PENDING

def test_wrong_issue_and_missing_rows_fail():
    store=MemoryStore();store.notes[0]["issue_number"]=999
    assert store.evaluate().criterion("notification_evidence").status==a.FAIL
    store=MemoryStore();store.notes.pop(0)
    assert store.evaluate().criterion("notification_evidence").status==a.FAIL

def test_partial_published_cycle_retains_existing_policy():
    store=MemoryStore();store.rows[0]["result"]="PARTIAL_SUCCESS"
    assert store.evaluate().status==a.STATUS_ACCEPTED

def test_per_run_accessor_not_truncated_by_recent_limit():
    store=MemoryStore()
    # Synthetic volume beyond global accessor cap; all seven dates remain complete.
    store.notes=[];store.grades={}
    for i,row in enumerate(store.rows):
        row["usage"]["counts"]["reported"]=40
        for j in range(40):
            k=i*40+j+1
            store.notes.append(dict(run_id=row["run_id"],github_repo_id=k,score=75,issue_number=i+1))
            store.grades[k]=grade(k)
    report=store.evaluate()
    assert report.status==a.STATUS_ACCEPTED
    assert report.metrics["notified_repositories"]==280

@pytest.mark.parametrize("key,value",[
    ("calls_made",None),("calls_made",True),("calls_made",-1),("calls_made","0"),
    ("max_calls",None),("max_calls",-1),("max_calls",False),
    ("cost",None),("cost",-0.1),("cost",float("nan")),("cost",float("inf")),("cost","0"),
])
def test_missing_or_invalid_usage_cannot_certify_budget(key,value):
    store=MemoryStore()
    store.rows[0]["usage"][key]=value
    r=store.evaluate()
    assert r.status==a.STATUS_PENDING
    assert r.criterion("no_budget_overruns").status==a.PENDING
    assert r.metrics["llm_calls"] is None and r.metrics["llm_cost"] is None
    assert r.metrics["projected_monthly_llm_cost"] is None

def test_known_overrun_still_fails_with_other_usage_missing():
    store=MemoryStore()
    store.rows[0]["usage"].update(calls_made=1,max_calls=0,cost=None)
    assert store.evaluate().criterion("no_budget_overruns").status==a.FAIL

def test_explicit_zero_budget_and_zero_usage_are_valid():
    store=MemoryStore();store.rows[0]["usage"].update(calls_made=0,max_calls=0,cost=0)
    r=store.evaluate()
    assert r.status==a.STATUS_ACCEPTED and r.metrics["llm_cost"]==0

def test_structurally_valid_orphan_rejected_by_all_state_integrity_boundaries(tmp_path):
    import sqlite3, hashlib, json, gzip
    from contextlib import closing
    from hidden_gems.history import live_state_guard as st, state_branch as sb
    folder=tmp_path/"state";folder.mkdir()
    f=folder/"history.sqlite3"
    rid="RUN-20270104T080000Z"
    with closing(sqlite3.connect(f)) as db:
        db.execute("create table runs(run_id text primary key,started_at text,result text,dry_run integer)")
        db.execute("create table notifications(notification_id integer primary key,run_id text references runs(run_id))")
        db.execute("insert into runs values(?,?,?,?)",(rid,"2027-01-04T08:00:00Z","SUCCESS",0))
        db.execute("insert into notifications values(1,'missing')")
        db.commit()
        assert db.execute("pragma integrity_check").fetchone()[0]=="ok"
        assert db.execute("pragma foreign_key_check").fetchone() is not None
    data=f.read_bytes();h=hashlib.sha256(data).hexdigest()
    (folder/"state_manifest.json").write_text(json.dumps({"schema_version":"STATE_MANIFEST_V1",
        "state_timestamp":"2027-01-04T08:00:00Z","report_state":"REPORT_PUBLISHED","pending_report_fingerprint":None,
        "last_run_id":rid,"last_run_result":"SUCCESS","db_sha256":h,"db_bytes":len(data),"backups":[]}),encoding="utf-8")
    assert not sb._sqlite_integrity_ok(f)
    with pytest.raises(st.LiveStateError,match="foreign_key_check"):
        st.verify_state(folder)
    archive=tmp_path/f"history-prev-{h}-{rid}.sqlite3.gz"
    archive.write_bytes(gzip.compress(data))
    dest=tmp_path/"restored.sqlite3"
    with pytest.raises(st.LiveStateError,match="foreign_key_check"):
        st.restore_backup(archive,dest)
    assert not dest.exists()
    assert f.read_bytes()==data

def test_publication_without_reconciled_report_state_is_not_certified():
    store=MemoryStore()
    store.rows[0]["report_state"]="NONE"
    assert store.evaluate().criterion("notification_evidence").status==a.FAIL
