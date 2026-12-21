"""Fail-closed, expiring authorization for the V1 scheduled producer.

One owner-managed annotated Git tag is the lease, not an activation flag.
The producer only reads it using the existing job GITHUB_TOKEN. No date is
authorized by this module alone. An immutable tag object is pinned at mode
resolution; each subsequent write boundary checks its current reference.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

import httpx

REPOSITORY = "JoanAbad82/github-hidden-gems"
SCORING_SHA256 = "5c97f97fea0c27e09bd7b25f7798282206365b68badb3f9957a125973f98ec92"
LEASE_TAG = "hidden-gems-v1-live-lease"
LEASE_REF = f"refs/tags/{LEASE_TAG}"
REF_PATH = f"/repos/{REPOSITORY}/git/ref/tags/{LEASE_TAG}"
TAG_PATH = f"/repos/{REPOSITORY}/git/tags/"
LEASE_SCHEMA = "HIDDEN_GEMS_LIVE_LEASE_V1"
PIN_ENV = "HIDDEN_GEMS_V1_LEASE_SHA"
WORKFLOW_REF = f"{REPOSITORY}/.github/workflows/daily_discovery.yml@refs/heads/main"
PHASES = ("mode", "pre-run", "issue-post", "pre-stage", "pre-state", "pre-push")
SHA_RE = re.compile(r"[0-9a-f]{40}\Z")
MIDNIGHT_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T00:00:00Z\Z")
DURATION = timedelta(days=7)
CUTOFF_MARGIN = timedelta(hours=1)
API_ORIGIN = "https://api.github.com"
MAX_JSON = 65536


class UTCWindowDenied(RuntimeError):
    """No live effect is authorized when the lease cannot be established."""


def _need(condition: bool, code: str) -> None:
    if not condition:
        raise UTCWindowDenied(code)


def _sha(value: Any) -> bool:
    return isinstance(value, str) and SHA_RE.fullmatch(value) is not None


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        _need(key not in result, "V1_LEASE_DUPLICATE_KEY")
        result[key] = value
    return result


def _json_object(raw: str | bytes) -> dict[str, Any]:
    try:
        _need(len(raw) <= MAX_JSON, "V1_LEASE_RESPONSE_SIZE")
        data = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, UnicodeError, RecursionError):
        raise UTCWindowDenied("V1_LEASE_INVALID_JSON") from None
    _need(isinstance(data, dict), "V1_LEASE_INVALID_JSON")
    return data


def _midnight(value: Any) -> datetime:
    _need(isinstance(value, str) and MIDNIGHT_RE.fullmatch(value) is not None,
          "V1_LEASE_INVALID_UTC_DATE")
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise UTCWindowDenied("V1_LEASE_INVALID_UTC_DATE") from None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _checked_time(clock: Callable[[], datetime]) -> datetime:
    at = clock()
    _need(isinstance(at, datetime) and at.tzinfo is not None and at.utcoffset() is not None,
          "V1_UTC_NAIVE_CLOCK")
    return at.astimezone(timezone.utc)


def _read_api(path: str, token: str | None) -> dict[str, Any]:
    """One bounded GET, fixed origin, no redirects/proxy/cache reuse/retries.
    Never emit provider response bodies, headers or authentication errors.
    """
    _need(isinstance(token, str) and bool(token), "V1_LEASE_JOB_TOKEN_MISSING")
    _need(path == REF_PATH or (path.startswith(TAG_PATH) and _sha(path[len(TAG_PATH):])),
          "V1_LEASE_API_PATH")
    try:
        with httpx.Client(
            base_url=API_ORIGIN,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Cache-Control": "no-cache, no-store",
                "Pragma": "no-cache",
            },
            timeout=httpx.Timeout(5.0),
            follow_redirects=False,
            trust_env=False,
        ) as client:
            response = client.get(path)
            _need(response.status_code == 200, "V1_LEASE_REFERENCE_UNAVAILABLE")
            return _json_object(response.content)
    except UTCWindowDenied:
        raise
    except Exception:
        raise UTCWindowDenied("V1_LEASE_READ_FAILED") from None


def _ref_sha(read_json: Callable[[str], Mapping[str, Any]]) -> str:
    data = read_json(REF_PATH)
    _need(isinstance(data, Mapping) and data.get("ref") == LEASE_REF,
          "V1_LEASE_WRONG_REF")
    obj = data.get("object")
    _need(isinstance(obj, Mapping) and obj.get("type") == "tag" and _sha(obj.get("sha")),
          "V1_LEASE_ANNOTATED_TAG_REQUIRED")
    return obj["sha"]


def _identity(e: Mapping[str, str]) -> str:
    _need(e.get("HIDDEN_GEMS_V1_UTC_GUARD") == "1", "V1_UTC_GUARD_DISABLED")
    _need(e.get("GITHUB_ACTIONS") == "true" and e.get("GITHUB_EVENT_NAME") == "schedule",
          "V1_UTC_EVENT_NOT_SCHEDULE")
    _need(e.get("GITHUB_REF") == "refs/heads/main", "V1_UTC_WRONG_GIT_REF")
    _need(e.get("GITHUB_RUN_ATTEMPT") == "1", "V1_UTC_RERUN_FORBIDDEN")
    _need(e.get("GITHUB_REPOSITORY") == REPOSITORY, "V1_UTC_WRONG_REPOSITORY")
    release = e.get("GITHUB_SHA")
    _need(_sha(release), "V1_UTC_MALFORMED_GITHUB_SHA")
    _need(e.get("GITHUB_WORKFLOW_REF") == WORKFLOW_REF
          and e.get("GITHUB_WORKFLOW_SHA") == release, "V1_LEASE_WRONG_WORKFLOW")
    _need(e.get("LLM_ENABLED") == "false", "V1_UTC_LLM_MUST_REMAIN_FALSE")
    scoring_path = Path(__file__).resolve().parents[2] / "config" / "scoring.yml"
    try:
        sha = hashlib.sha256(scoring_path.read_bytes()).hexdigest()
    except OSError:
        raise UTCWindowDenied("V1_UTC_SCORING_NOT_VERIFIABLE") from None
    _need(sha == SCORING_SHA256, "V1_UTC_SCORING_SHA_DRIFT")
    return release


def _lease_window(tag: Mapping[str, Any], pin: str, release: str) -> tuple[datetime, datetime]:
    _need(isinstance(tag, Mapping) and tag.get("sha") == pin
          and tag.get("tag") == LEASE_TAG, "V1_LEASE_WRONG_TAG")
    obj = tag.get("object")
    _need(isinstance(obj, Mapping) and obj.get("type") == "commit"
          and obj.get("sha") == release, "V1_LEASE_RELEASE_MISMATCH")
    message = tag.get("message")
    _need(isinstance(message, str), "V1_LEASE_INVALID_JSON")
    lease = _json_object(message)
    _need(set(lease) == {"schema", "repository", "release_sha", "scoring_sha256",
                         "starts_at", "expires_at"}, "V1_LEASE_SCHEMA")
    _need(lease["schema"] == LEASE_SCHEMA and lease["repository"] == REPOSITORY
          and lease["release_sha"] == release
          and lease["scoring_sha256"] == SCORING_SHA256, "V1_LEASE_BINDING_MISMATCH")
    start, end = _midnight(lease["starts_at"]), _midnight(lease["expires_at"])
    _need(end - start == DURATION, "V1_LEASE_NOT_SEVEN_UTC_DAYS")
    return start, end - CUTOFF_MARGIN


def _authorize(
    phase: str, *,
    clock: Callable[[], datetime] | None = None,
    environ: Mapping[str, str] | None = None,
    read_json: Callable[[str], Mapping[str, Any]] | None = None,
) -> tuple[datetime, str]:
    _need(phase in PHASES, "V1_LEASE_UNKNOWN_PHASE")
    e = os.environ if environ is None else environ
    release = _identity(e)
    get_time = _utcnow if clock is None else clock
    before = _checked_time(get_time)
    reader = read_json if read_json is not None else lambda path: _read_api(path, e.get("GITHUB_TOKEN"))

    # Mode can select a lease. An already-running job can never adopt a new
    # lease: the immutable tag object SHA must match the pinned mode output.
    pin = _ref_sha(reader) if phase == "mode" else e.get(PIN_ENV)
    _need(_sha(pin), "V1_LEASE_PIN_REQUIRED")
    start, cutoff = _lease_window(reader(TAG_PATH + pin), pin, release)
    _need(start <= before < cutoff, "V1_UTC_OUTSIDE_PRODUCER_WINDOW")

    # Read the mutable ref LAST, even though the immutable object still exists
    # after deletion. Then recheck fresh UTC: a slow GET cannot extend a lease.
    _need(_ref_sha(reader) == pin, "V1_LEASE_REVOKED_OR_REPLACED")
    after = _checked_time(get_time)
    _need(after >= before, "V1_UTC_CLOCK_ROLLBACK")
    _need(start <= after < cutoff, "V1_UTC_OUTSIDE_PRODUCER_WINDOW")
    return after, pin


def require_live_window(
    phase: str, *,
    clock: Callable[[], datetime] | None = None,
    environ: Mapping[str, str] | None = None,
    read_json: Callable[[str], Mapping[str, Any]] | None = None,
) -> datetime:
    """Check immediately before a live boundary; never downgrade mid-run."""
    _need(phase != "mode", "V1_LEASE_MODE_NOT_WRITE_AUTHORIZATION")
    return _authorize(phase, clock=clock, environ=environ, read_json=read_json)[0]


def live_day_recorded(history: Path, at: datetime) -> bool:
    """Check all rows of the verified snapshot, including silent live runs."""
    uri = history.resolve().as_uri() + "?mode=ro"
    recorded = False
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            for stamp, dry, report in db.execute(
                "SELECT started_at, dry_run, report_state FROM runs"
            ):
                _need(report != "PENDING_REPORT", "V1_REPORT_RECONCILIATION_REQUIRED")
                _need(dry in (0, 1), "V1_INVALID_RUN_MODE")
                if dry:
                    continue
                started = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                _need(started.tzinfo is not None, "V1_INVALID_LIVE_TIMESTAMP")
                started = started.astimezone(timezone.utc)
                _need(started <= at, "V1_LIVE_HISTORY_IN_FUTURE")
                recorded |= started.date() == at.date()
    except (sqlite3.Error, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise UTCWindowDenied("V1_LIVE_HISTORY_INVALID") from exc
    return recorded


def resolve_run_mode(*, history: Path | None = None, **kwargs: Any) -> tuple[bool, str]:
    """Only initial resolution may fall back to dry-run. Legacy true is inert."""
    try:
        at, pin = _authorize("mode", **kwargs)
    except UTCWindowDenied as exc:
        print(f"V1_LEASE_MODE=DRY_RUN reason={exc}", file=sys.stderr)
        return True, ""
    if history is not None and live_day_recorded(history, at):
        print("V1_LEASE_MODE=DRY_RUN reason=V1_LIVE_DAY_ALREADY_RECORDED", file=sys.stderr)
        return True, ""
    return False, pin


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="V1 expiring live authorization")
    parser.add_argument("--phase", required=True, choices=PHASES)
    parser.add_argument("--history", type=Path)
    args = parser.parse_args(argv)
    if args.phase == "mode":
        try:
            dry, pin = resolve_run_mode(history=args.history)
        except UTCWindowDenied as exc:
            print(f"V1_LEASE_DENIED phase=mode reason={exc}", file=sys.stderr)
            return 3
        # Output is consumed by GITHUB_OUTPUT. Only fixed keys and validated
        # lower-case hex enter the workflow; no arbitrary lease message.
        print(f"dry_run={str(dry).lower()}\nlease_sha={pin}")
        return 0
    try:
        at = require_live_window(args.phase)
    except UTCWindowDenied as exc:
        print(f"V1_LEASE_DENIED phase={args.phase} reason={exc}", file=sys.stderr)
        return 3
    print(f"V1_UTC_GUARD=PASS phase={args.phase} utc={at.isoformat()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
