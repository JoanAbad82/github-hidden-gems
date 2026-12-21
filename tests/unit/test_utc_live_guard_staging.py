"""Deterministic adversarial regression of the V1 producer lease.
Dates, Git objects and tokens are synthetic; never contact GitHub.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import yaml

from hidden_gems.github.client import GitHubClient
from hidden_gems import utc_live_guard as g

MAIN_SHA = "a" * 40
PIN = "b" * 40
OTHER = "c" * 40
START = datetime(2032, 1, 2, tzinfo=timezone.utc)
END = START + timedelta(days=7)
CUTOFF = END - timedelta(hours=1)
ISSUE_PATH = f"/repos/{g.REPOSITORY}/issues"
WRITE_PHASES = tuple(p for p in g.PHASES if p != "mode")


class FakeLease:
    def __init__(self):
        self.ref = PIN
        self.ref_type = "tag"
        self.ref_name = g.LEASE_REF
        self.tag_sha = PIN
        self.tag_name = g.LEASE_TAG
        self.target = MAIN_SHA
        self.target_type = "commit"
        self.manifest = {
            "schema": g.LEASE_SCHEMA, "repository": g.REPOSITORY,
            "release_sha": MAIN_SHA, "scoring_sha256": g.SCORING_SHA256,
            "starts_at": "2032-01-02T00:00:00Z",
            "expires_at": "2032-01-09T00:00:00Z",
        }
        self.message = None
        self.calls = []
        self.after_tag = None
    def read(self, path):
        self.calls.append(path)
        if path == g.REF_PATH:
            if self.ref is None:
                raise g.UTCWindowDenied("V1_LEASE_REFERENCE_UNAVAILABLE")
            return {"ref": self.ref_name, "object": {"type": self.ref_type, "sha": self.ref}}
        assert path == g.TAG_PATH + PIN
        result = {
            "sha": self.tag_sha, "tag": self.tag_name,
            "object": {"type": self.target_type, "sha": self.target},
            "message": json.dumps(self.manifest) if self.message is None else self.message,
        }
        if self.after_tag is not None:
            self.after_tag()
        return result


@pytest.fixture
def pilot_env():
    return {
        "HIDDEN_GEMS_V1_UTC_GUARD": "1", "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "schedule", "GITHUB_REF": "refs/heads/main",
        "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REPOSITORY": g.REPOSITORY,
        "GITHUB_SHA": MAIN_SHA, "GITHUB_WORKFLOW_REF": g.WORKFLOW_REF,
        "GITHUB_WORKFLOW_SHA": MAIN_SHA, "LLM_ENABLED": "false",
        g.PIN_ENV: PIN, "HIDDEN_GEMS_SCHEDULED_LIVE": "true",
    }


@pytest.fixture
def lease():
    return FakeLease()


def allow(env, lease, at=START, phase="issue-post"):
    return g.require_live_window(phase, clock=lambda: at, environ=env, read_json=lease.read)


def mode(env, lease, at=START):
    return g.resolve_run_mode(clock=lambda: at, environ=env, read_json=lease.read)


def install(monkeypatch, env, lease):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(g, "_read_api", lambda path, token: lease.read(path))


@pytest.mark.parametrize("instant", [
    START, START + timedelta(seconds=1), START + timedelta(days=3),
    CUTOFF - timedelta(microseconds=1),
    (CUTOFF - timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=2))),
])
def test_inclusive_start_and_strict_cutoff(pilot_env, lease, instant):
    assert allow(pilot_env, lease, instant) == instant.astimezone(timezone.utc)


@pytest.mark.parametrize("instant", [
    START - timedelta(microseconds=1), CUTOFF,
    CUTOFF + timedelta(microseconds=1), END, END + timedelta(days=1),
])
def test_reject_outside_authorized_window(pilot_env, lease, instant):
    with pytest.raises(g.UTCWindowDenied, match="OUTSIDE_PRODUCER_WINDOW"):
        allow(pilot_env, lease, instant)
    assert mode(pilot_env, lease, instant) == (True, "")


@pytest.mark.parametrize(("key", "bad"), [
    ("HIDDEN_GEMS_V1_UTC_GUARD", ""), ("GITHUB_ACTIONS", "false"),
    ("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_REPOSITORY", "other/repo"),
    ("GITHUB_REF", "refs/heads/feature"), ("GITHUB_RUN_ATTEMPT", "2"),
    ("GITHUB_SHA", "0" * 39), ("LLM_ENABLED", "true"),
    ("GITHUB_WORKFLOW_REF", "other.yml"), ("GITHUB_WORKFLOW_SHA", OTHER),
])
def test_identity_fail_closed(pilot_env, lease, key, bad):
    pilot_env[key] = bad
    with pytest.raises(g.UTCWindowDenied):
        allow(pilot_env, lease)
    assert mode(pilot_env, lease) == (True, "")
    assert lease.calls == []


def test_ambiguous_clock_and_clock_rollback(pilot_env, lease):
    with pytest.raises(g.UTCWindowDenied, match="NAIVE"):
        allow(pilot_env, lease, datetime(2032, 1, 2))
    clock = iter([START + timedelta(seconds=2), START + timedelta(seconds=1)])
    with pytest.raises(g.UTCWindowDenied, match="CLOCK_ROLLBACK"):
        g.require_live_window("pre-push", clock=lambda: next(clock),
                              environ=pilot_env, read_json=lease.read)


def test_mode_pins_tag_not_boolean(pilot_env, lease):
    pilot_env.pop(g.PIN_ENV)
    assert mode(pilot_env, lease) == (False, PIN)
    assert lease.calls == [g.REF_PATH, g.TAG_PATH + PIN, g.REF_PATH]
    lease.ref = None
    for value in ("true", "false", "", "invalid"):
        pilot_env["HIDDEN_GEMS_SCHEDULED_LIVE"] = value
        assert mode(pilot_env, lease) == (True, "")


@pytest.mark.parametrize("change", ["missing_pin", "different_pin", "lightweight",
                                     "wrong_ref", "wrong_tag", "wrong_tag_sha",
                                     "wrong_target", "nested_tag", "deleted", "replaced"])
def test_reference_and_release_identity(pilot_env, lease, change):
    if change == "missing_pin": pilot_env.pop(g.PIN_ENV)
    elif change == "different_pin": pilot_env[g.PIN_ENV] = "not-a-sha"
    elif change == "lightweight": lease.ref_type = "commit"
    elif change == "wrong_ref": lease.ref_name = "refs/tags/other"
    elif change == "wrong_tag": lease.tag_name = "other"
    elif change == "wrong_tag_sha": lease.tag_sha = OTHER
    elif change == "wrong_target": lease.target = OTHER
    elif change == "nested_tag": lease.target_type = "tag"
    elif change == "deleted": lease.ref = None
    elif change == "replaced": lease.ref = OTHER
    with pytest.raises(g.UTCWindowDenied):
        allow(pilot_env, lease)


@pytest.mark.parametrize(("field", "value"), [
    ("schema", "V0"), ("repository", "other/repo"), ("release_sha", OTHER),
    ("scoring_sha256", "0" * 64), ("starts_at", "2032-01-02"),
    ("starts_at", "2032-01-02T00:00:00+00:00"),
    ("starts_at", "2032-01-02T01:00:00Z"), ("starts_at", "2032-02-31T00:00:00Z"),
    ("expires_at", "2032-01-10T00:00:00Z"), ("expires_at", "2032-01-08T00:00:00Z"),
    ("expires_at", True), ("extra", "unexpected"),
])
def test_bad_manifest_fails_closed(pilot_env, lease, field, value):
    lease.manifest[field] = value
    with pytest.raises(g.UTCWindowDenied):
        allow(pilot_env, lease)
    assert mode(pilot_env, lease) == (True, "")


@pytest.mark.parametrize("message", ["true", "false", "{}", "[]", "not-json",
    '{"schema":"x","schema":"y"}', pytest.param(" " * (g.MAX_JSON + 1), id="oversized-json")])
def test_invalid_or_legacy_tag_message(pilot_env, lease, message):
    lease.message = message
    assert mode(pilot_env, lease) == (True, "")


@pytest.mark.parametrize("phase", WRITE_PHASES)
def test_revocation_before_each_boundary(pilot_env, lease, phase):
    assert allow(pilot_env, lease, phase=phase)
    lease.ref = None
    with pytest.raises(g.UTCWindowDenied):
        allow(pilot_env, lease, phase=phase)


@pytest.mark.parametrize("new_ref", [None, OTHER])
def test_revocation_during_tag_read(pilot_env, lease, new_ref):
    lease.after_tag = lambda: setattr(lease, "ref", new_ref)
    assert mode(pilot_env, lease) == (True, "")
    with pytest.raises(g.UTCWindowDenied):
        allow(pilot_env, lease)


@pytest.mark.parametrize("phase", WRITE_PHASES)
def test_slow_authorization_cannot_cross_cutoff(pilot_env, lease, phase):
    clock = iter([CUTOFF - timedelta(microseconds=1), CUTOFF])
    with pytest.raises(g.UTCWindowDenied, match="OUTSIDE_PRODUCER_WINDOW"):
        g.require_live_window(phase, clock=lambda: next(clock), environ=pilot_env, read_json=lease.read)


def test_score_hash_drift_denied_without_writing_files(monkeypatch, pilot_env, lease):
    real = Path.read_bytes
    def tamper(self):
        if self.name == "scoring.yml":
            return b"ATTACK_CONFIG_MOCK"
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", tamper)
    with pytest.raises(g.UTCWindowDenied, match="SCORING_SHA_DRIFT"):
        allow(pilot_env, lease)
    assert lease.calls == []


def test_api_is_fixed_read_only_and_denies_redirect_error(monkeypatch, capsys):
    requests = []
    actual = httpx.Client
    def fake(req):
        requests.append(req)
        return httpx.Response(200, json={"ref": g.LEASE_REF, "object": {"type": "tag", "sha": PIN}})
    def factory(**kwargs):
        assert kwargs["trust_env"] is False
        assert kwargs["follow_redirects"] is False
        assert kwargs["base_url"] == "https://api.github.com"
        return actual(**kwargs, transport=httpx.MockTransport(fake))
    monkeypatch.setattr(g.httpx, "Client", factory)
    assert g._read_api(g.REF_PATH, "SYNTHETIC_TEST_TOKEN")["ref"] == g.LEASE_REF
    assert len(requests) == 1
    assert requests[0].method == "GET"
    assert requests[0].url.host == "api.github.com"
    assert requests[0].headers["Cache-Control"] == "no-cache, no-store"
    with pytest.raises(g.UTCWindowDenied):
        g._read_api("https://foreign.invalid/", "SYNTHETIC_TEST_TOKEN")
    def reject(req):
        return httpx.Response(302, headers={"Location": "https://foreign.invalid/"}, text="SYNTHETIC_TEST_TOKEN")
    def redirect_factory(**kwargs):
        return actual(**kwargs, transport=httpx.MockTransport(reject))
    monkeypatch.setattr(g.httpx, "Client", redirect_factory)
    with pytest.raises(g.UTCWindowDenied) as err:
        g._read_api(g.REF_PATH, "SYNTHETIC_TEST_TOKEN")
    assert "SYNTHETIC_TEST_TOKEN" not in str(err.value)
    assert "SYNTHETIC_TEST_TOKEN" not in capsys.readouterr().out


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_provider_failure_denies_mode_and_writes(monkeypatch, pilot_env, status):
    real = httpx.Client
    seen = []
    def fail(req):
        seen.append(req)
        return httpx.Response(status, json={"message": "synthetic"})
    monkeypatch.setattr(g.httpx, "Client", lambda **kw: real(**kw, transport=httpx.MockTransport(fail)))
    pilot_env["GITHUB_TOKEN"] = "SYNTHETIC_TEST_TOKEN"
    assert g.resolve_run_mode(clock=lambda: START, environ=pilot_env) == (True, "")
    with pytest.raises(g.UTCWindowDenied):
        g.require_live_window("pre-push", clock=lambda: START, environ=pilot_env)
    assert len(seen) == 2  # no retry on unknown authorization


def test_provider_transport_failure_denies(monkeypatch, pilot_env):
    real = httpx.Client
    def fail(req):
        raise httpx.ConnectError("synthetic transport outage", request=req)
    monkeypatch.setattr(g.httpx, "Client", lambda **kw: real(**kw, transport=httpx.MockTransport(fail)))
    pilot_env["GITHUB_TOKEN"] = "SYNTHETIC_TEST_TOKEN"
    assert g.resolve_run_mode(clock=lambda: START, environ=pilot_env) == (True, "")
    with pytest.raises(g.UTCWindowDenied, match="READ_FAILED"):
        g.require_live_window("pre-push", clock=lambda: START, environ=pilot_env)


def test_issue_http_post_inside_window(monkeypatch, app_config, pilot_env, lease):
    install(monkeypatch, pilot_env, lease)
    posts = []
    def respond(req):
        posts.append(req)
        return httpx.Response(201, json={"number": 1})
    c = GitHubClient(app_config, transport=httpx.MockTransport(respond), clock=lambda: START)
    try:
        c.post_json(ISSUE_PATH, {"title": "fake"})
    finally:
        c.close()
    assert len(posts) == 1
    assert lease.calls == [g.TAG_PATH + PIN, g.REF_PATH]


@pytest.mark.parametrize("at", [START - timedelta(seconds=1), CUTOFF])
def test_issue_post_blocked_without_transport_call(monkeypatch, app_config, pilot_env, lease, at):
    install(monkeypatch, pilot_env, lease)
    c = GitHubClient(app_config, transport=httpx.MockTransport(lambda req: pytest.fail("POST reached")),
                     clock=lambda: at)
    try:
        with pytest.raises(g.UTCWindowDenied):
            c.post_json(ISSUE_PATH, {"title": "fake"})
    finally:
        c.close()


@pytest.mark.parametrize("reason", ["expiry", "revoked", "replaced", "transport"])
def test_post_retry_rechecks_after_backoff(monkeypatch, app_config, pilot_env, lease, reason):
    install(monkeypatch, pilot_env, lease)
    now = [CUTOFF - timedelta(seconds=1)]
    posts = []
    def respond(req):
        posts.append(req)
        if reason == "transport":
            raise httpx.ConnectError("synthetic", request=req)
        return httpx.Response(500, json={"error": "transient"})
    def sleep(_):
        if reason == "expiry": now[0] = CUTOFF
        elif reason == "replaced": lease.ref = OTHER
        else: lease.ref = None
    c = GitHubClient(app_config, transport=httpx.MockTransport(respond),
                     clock=lambda: now[0], sleep=sleep)
    try:
        with pytest.raises(g.UTCWindowDenied):
            c.post_json(ISSUE_PATH, {"title": "fake"})
    finally:
        c.close()
    assert len(posts) == 1


@pytest.mark.parametrize("path", [ISSUE_PATH, ISSUE_PATH.lower(), ISSUE_PATH + "/"])
def test_manual_dispatch_never_publishes(monkeypatch, app_config, pilot_env, lease, path):
    pilot_env["GITHUB_EVENT_NAME"] = "workflow_dispatch"
    install(monkeypatch, pilot_env, lease)
    c = GitHubClient(app_config, transport=httpx.MockTransport(lambda r: pytest.fail("POST reached")),
                     clock=lambda: START)
    try:
        with pytest.raises(g.UTCWindowDenied, match="EVENT_NOT_SCHEDULE"):
            c.post_json(path, {"title": "fake"})
    finally:
        c.close()


def test_http_read_only_allowed_after_end(monkeypatch, app_config, pilot_env, lease):
    install(monkeypatch, pilot_env, lease)
    c = GitHubClient(app_config, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])),
                     clock=lambda: END)
    try:
        assert c.get_json(ISSUE_PATH) == []
    finally:
        c.close()
    assert lease.calls == []


def test_workflow_guards_before_live_issues_and_state_push(repo_root):
    text = (repo_root / ".github/workflows/daily_discovery.yml").read_text(encoding="utf-8")
    job = yaml.safe_load(text)["jobs"]["discover"]
    assert job["timeout-minutes"] <= 45
    assert job["env"]["HIDDEN_GEMS_V1_UTC_GUARD"] == "1"
    assert "HIDDEN_GEMS_SCHEDULED_LIVE" not in text
    assert job["permissions"] == {"contents": "write", "issues": "write"}
    steps = {step["name"]: step for step in job["steps"]}
    assert steps["Checkout main"]["with"]["ref"] == "main"
    mode = steps["Resolve run mode"]["run"]
    assert "V1_MANUAL_LIVE_FORBIDDEN" in mode
    assert "V1_LLM_MUST_REMAIN_FALSE" in mode
    assert 'test "$(git rev-parse HEAD)" = "$GITHUB_SHA"' in mode
    assert "utc_live_guard --phase mode" in mode
    run = steps["Run discovery"]["run"]
    assert run.index("utc_live_guard --phase pre-run") < run.index("--live")
    stage = steps["Stage verified live snapshot and restorable backup"]
    persist = steps["Persist state branch"]
    for step in (steps["Run discovery"], stage, persist):
        assert step["env"][g.PIN_ENV] == "$" + "{{ steps.mode.outputs.lease_sha }}"
    for step in (stage, persist):
        assert step["if"] == "$" + "{{ steps.mode.outputs.dry_run == 'false' }}"
    assert stage["run"].index("utc_live_guard --phase pre-stage") < stage["run"].index("stage-live")
    assert persist["run"].index("utc_live_guard --phase pre-state") < persist["run"].index("git add")
    assert persist["run"].index("utc_live_guard --phase pre-push") < persist["run"].index("timeout 60s git push origin HEAD:state")
    assert text.count("git push origin HEAD:state") == 1


def test_cli_mode_output_contains_only_fixed_keys(monkeypatch, capsys, pilot_env, lease):
    install(monkeypatch, pilot_env, lease)
    monkeypatch.setattr(g, "_utcnow", lambda: START)
    assert g.main(["--phase", "mode"]) == 0
    assert capsys.readouterr().out == f"dry_run=false\nlease_sha={PIN}\n"
    lease.ref = None
    assert g.main(["--phase", "mode"]) == 0
    assert capsys.readouterr().out == "dry_run=true\nlease_sha=\n"
    assert g.main(["--phase", "pre-push"]) == 3


def test_missing_job_token_denies_without_network(monkeypatch, pilot_env):
    pilot_env.pop("GITHUB_TOKEN", None)
    monkeypatch.setattr(g.httpx, "Client", lambda **kw: pytest.fail("HTTP client reached"))
    assert g.resolve_run_mode(clock=lambda: START, environ=pilot_env) == (True, "")
    with pytest.raises(g.UTCWindowDenied, match="JOB_TOKEN_MISSING"):
        g.require_live_window("pre-push", clock=lambda: START, environ=pilot_env)


@pytest.mark.parametrize(("step_name", "denied_phase"), [
    ("Run discovery", "pre-run"),
    ("Stage verified live snapshot and restorable backup", "pre-stage"),
    ("Persist state branch", "pre-state"),
    ("Persist state branch", "pre-push"),
])
def test_actual_shell_stops_at_denied_guard(repo_root, step_name, denied_phase):
    # Execute the real workflow script with all possible write commands
    # shadowed by local shell functions. No GitHub, Python or Git operation.
    bash = (Path(r"C:\Program Files\Git\bin\bash.exe") if os.name == "nt"
            else Path(shutil.which("bash") or "missing"))
    if not bash.is_file():
        pytest.skip("Bash executable unavailable")
    job = yaml.safe_load((repo_root / ".github/workflows/daily_discovery.yml").read_text(
        encoding="utf-8"))["jobs"]["discover"]
    step = next(s for s in job["steps"] if s["name"] == step_name)
    stubs = """
python() {
  case "$*" in
    *"utc_live_guard --phase $DENY_PHASE") echo "DENIED=$DENY_PHASE"; return 3 ;;
    *"utc_live_guard --phase "*) return 0 ;;
    *"live_state_guard verify "*) return 0 ;;
    *"live_state_guard stage-live "*) echo UNEXPECTED_MUTATION; return 91 ;;
    *) echo UNEXPECTED_COMMAND; return 92 ;;
  esac
}
git() {
  case "$1" in
    config|add|commit) return 0 ;;
    diff) return 1 ;;
    *) echo UNEXPECTED_COMMAND; return 92 ;;
  esac
}
hidden-gems() { echo UNEXPECTED_MUTATION; return 91; }
timeout() { echo UNEXPECTED_MUTATION; return 91; }
"""
    env = {**os.environ, "DRY_RUN": "false", "DENY_PHASE": denied_phase}
    result = subprocess.run([str(bash), "--noprofile", "--norc", "-c",
                             stubs + "\n" + step["run"]], env=env,
                            capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 3, result.stderr
    assert "DENIED=" + denied_phase in result.stdout
    assert "UNEXPECTED_" not in result.stdout


@pytest.mark.parametrize("dry, result, report, blocked", [
    (0, "SUCCESS_NO_FINDINGS", "NONE", True),
    (0, "SUCCESS", "REPORT_PUBLISHED", True),
    (1, "SUCCESS", "NONE", False),
])
def test_daily_history_serialized_jobs(tmp_path, monkeypatch, capsys, pilot_env, lease,
                                       dry, result, report, blocked):
    import sqlite3

    install(monkeypatch, pilot_env, lease)
    monkeypatch.setattr(g, "_utcnow", lambda: START)
    path = tmp_path / "history.sqlite3"
    # Exercise the actual mode invocation, including the original workflow.
    root = Path(__file__).resolve().parents[2]
    workflow = (root / ".github/workflows/daily_discovery.yml").read_text(encoding="utf-8")
    line = next(line for line in workflow.splitlines() if "utc_live_guard --phase mode" in line)
    args = line.split("utc_live_guard ")[1].split(">>")[0].split()
    if "--history" in args:
        assert args[-1] == "../state/history.sqlite3"
        args[-1] = str(path)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE runs(started_at, dry_run, result, report_state)")
        assert g.main(args) == 0
        assert "dry_run=false" in capsys.readouterr().out
        db.execute("INSERT INTO runs VALUES (?, ?, ?, ?)",
                   (START.isoformat(), dry, result, report))
    before = path.read_bytes()
    assert g.main(args) == 0
    out = capsys.readouterr()
    assert ("dry_run=true" in out.out) == blocked
    assert ("V1_LIVE_DAY_ALREADY_RECORDED" in out.err) == blocked
    assert path.read_bytes() == before


def test_live_day_rollover_pending_and_invalid_history(tmp_path):
    import sqlite3

    path = tmp_path / "history.sqlite3"
    with pytest.raises(g.UTCWindowDenied, match="HISTORY_INVALID"):
        g.live_day_recorded(path, START)
    assert not path.exists()
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE runs(started_at, dry_run, report_state)")
        db.execute("INSERT INTO runs VALUES (?, 0, 'NONE')", (START.isoformat(),))
        db.commit()
        assert g.live_day_recorded(path, START + timedelta(days=1, seconds=-1))
        assert not g.live_day_recorded(path, START + timedelta(days=1))
        with pytest.raises(g.UTCWindowDenied, match="FUTURE"):
            g.live_day_recorded(path, START - timedelta(seconds=1))
        db.execute("UPDATE runs SET report_state='PENDING_REPORT'")
        db.commit()
        with pytest.raises(g.UTCWindowDenied, match="RECONCILIATION"):
            g.live_day_recorded(path, START + timedelta(days=1))
    path.write_bytes(b"corrupt")
    with pytest.raises(g.UTCWindowDenied, match="HISTORY_INVALID"):
        g.live_day_recorded(path, START)
