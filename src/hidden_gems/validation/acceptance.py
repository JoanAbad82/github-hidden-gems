"""Seven-cycle V1 acceptance gate (SPEC_V1 section 13, Task 18).

The gate is deliberately conservative:

* it never invents cycles -- missing days or fewer than seven consecutive real
  daily runs keep the status `PENDING_MULTI_DAY_VALIDATION`;
* it never claims a metric it cannot compute from evidence (an ungraded
  notification keeps the gate pending instead of being counted as useful);
* a single hard-safety violation (corruption, duplicate Issue, budget overrun,
  concurrent state conflict, exposed secret) fails the gate permanently for the
  evaluated window.

Everything here is read-only and deterministic; no network and no SQLite writes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

STATUS_ACCEPTED = "V1_ACCEPTED"
STATUS_NOT_ACCEPTED = "V1_NOT_ACCEPTED"
STATUS_PENDING = "PENDING_MULTI_DAY_VALIDATION"

PASS = "PASS"
FAIL = "FAIL"
PENDING = "PENDING"

GRADE_GOOD = "GOOD"
GRADE_MAYBE = "MAYBE"
GRADE_BAD = "BAD"
GRADES: tuple[str, ...] = (GRADE_GOOD, GRADE_MAYBE, GRADE_BAD)

USEFUL_GRADES: frozenset[str] = frozenset({GRADE_GOOD, GRADE_MAYBE})

#: Acceptable terminal states for one cycle (SPEC_V1 section 9).
CYCLE_RESULTS: tuple[str, ...] = (
    "SUCCESS",
    "SUCCESS_NO_FINDINGS",
    "PARTIAL_SUCCESS",
    "PARTIAL_SUCCESS_RATE_LIMIT",
)

SILENT_RESULT = "SUCCESS_NO_FINDINGS"
COMPLETE_CYCLE_RESULTS = frozenset({"SUCCESS", SILENT_RESULT})
# A094: first full UTC day after the owner's prospective policy decision.
# This is NOT a lease, activation date or permission to run.
PILOT_NOT_BEFORE = date(2026, 12, 28)
PILOT_COMPLETION_POLICY = "V1_FIXED_WINDOW_COMPLETE_LIVE_DAYS"


class AcceptanceError(ValueError):
    """Raised when acceptance evidence is structurally invalid."""


@dataclass(frozen=True)
class NotificationGrade:
    """One notified repository graded by a human (GOOD / MAYBE / BAD)."""

    github_repo_id: int
    grade: str
    score: int
    note: str = ""

    def __post_init__(self) -> None:
        if self.grade not in GRADES:
            raise AcceptanceError(f"invalid grade: {self.grade!r}")


@dataclass(frozen=True)
class CycleEvidence:
    """Everything the gate knows about one daily cycle."""

    run_id: str
    run_date: date
    result: str
    dry_run: bool = False
    integrity_ok: bool = True
    issues_created: int = 0
    duplicate_issues: int = 0
    budget_overruns: int = 0
    state_conflicts: int = 0
    secret_exposures: int = 0
    notifications: tuple[NotificationGrade, ...] = ()
    ungraded_notifications: int = 0
    llm_calls: int = 0
    llm_cache_hits: int = 0
    llm_cost: float = 0.0
    stage_counts: Mapping[str, int] = field(default_factory=dict)
    # Structured CycleEvidence callers supply adjudicated evidence. The raw
    # history adapter sets this explicitly; missing counters are not a pass.
    notification_evidence: str = PASS
    budget_evidence_complete: bool = True

    def __post_init__(self) -> None:
        if self.result not in CYCLE_RESULTS:
            raise AcceptanceError(f"invalid cycle result: {self.result!r}")
        if self.run_date is None:
            raise AcceptanceError("cycle requires a run_date")


@dataclass(frozen=True)
class AcceptanceCriteria:
    """Frozen acceptance floors (SPEC_V1 section 13)."""

    required_cycles: int = 7
    useful_discovery_rate_floor: float = 0.70
    exceptional_threshold: int = 85
    require_live_cycles: bool = True
    # None preserves historical rolling evaluation. A prospective pilot MUST
    # identify the exact authorized seven-day UTC interval.
    pilot_start: date | None = None

    def __post_init__(self) -> None:
        if self.pilot_start is None:
            return
        if type(self.pilot_start) is not date or self.pilot_start < PILOT_NOT_BEFORE:
            raise AcceptanceError("prospective pilot_start must be a UTC date on or after 2026-12-28")
        if type(self.required_cycles) is not int or self.required_cycles != 7 or self.require_live_cycles is not True:
            raise AcceptanceError("prospective pilot requires exactly seven live UTC days")
        try:
            self.pilot_start + timedelta(days=7)
        except OverflowError as exc:
            raise AcceptanceError("pilot interval exceeds supported date range") from exc


@dataclass(frozen=True)
class CriterionResult:
    name: str
    status: str
    detail: str


@dataclass(frozen=True)
class AcceptanceReport:
    status: str
    criteria: tuple[CriterionResult, ...]
    metrics: Mapping[str, Any] = field(default_factory=dict)
    blocking: tuple[str, ...] = ()

    def criterion(self, name: str) -> CriterionResult | None:
        for item in self.criteria:
            if item.name == name:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "blocking": list(self.blocking),
            "metrics": dict(self.metrics),
            "criteria": [
                {"name": item.name, "status": item.status, "detail": item.detail}
                for item in self.criteria
            ],
        }


# -- helpers --------------------------------------------------------------


def _daily_evidence_groups(
    cycles: Sequence[CycleEvidence],
) -> list[tuple[date, tuple[CycleEvidence, ...]]]:
    """Group UTC daily evidence, preferring live runs without discarding any.

    A dry run is not a live publication. When a live run exists for the day,
    the dry-run evidence must never shadow its actual notifications. Multiple
    live runs remain visible and cause an explicit FAIL (not cherry-picking).
    Dry-only days keep one deterministic representative and remain non-live.
    """
    by_day: dict[date, list[CycleEvidence]] = {}
    for cycle in cycles:
        by_day.setdefault(cycle.run_date, []).append(cycle)
    result: list[tuple[date, tuple[CycleEvidence, ...]]] = []
    for day in sorted(by_day):
        day_rows = by_day[day]
        live_rows = sorted(
            (row for row in day_rows if not row.dry_run),
            key=lambda row: row.run_id,
        )
        if live_rows:
            result.append((day, tuple(live_rows)))
        else:
            # A dry-only date cannot satisfy the production gate; select a
            # stable representative without inventing or duplicating a day.
            dry = max(day_rows, key=lambda row: row.run_id)
            result.append((day, (dry,)))
    return result


def _consecutive_daily_groups(
    cycles: Sequence[CycleEvidence],
) -> list[tuple[date, tuple[CycleEvidence, ...]]]:
    groups = _daily_evidence_groups(cycles)
    if not groups:
        return []
    tail = [groups[-1]]
    for group in reversed(groups[:-1]):
        if (tail[-1][0] - group[0]).days != 1:
            break
        tail.append(group)
    return list(reversed(tail))


def _trailing_consecutive(cycles: Sequence[CycleEvidence]) -> list[CycleEvidence]:
    """Flatten the most recent uninterrupted series of unique UTC days."""
    return [run for _, rows in _consecutive_daily_groups(cycles) for run in rows]


def _complete_live_dates(window: Sequence[CycleEvidence]) -> set[date]:
    """Only exactly one complete, non-dry-run row earns a UTC day."""
    return {
        day for day, rows in _daily_evidence_groups(window)
        if len(rows) == 1 and not rows[0].dry_run
        and rows[0].result in COMPLETE_CYCLE_RESULTS
    }


def _longest_complete_streak(days: set[date]) -> int:
    longest = streak = 0
    previous = None
    for day in sorted(days):
        streak = streak + 1 if previous is not None and (day - previous).days == 1 else 1
        longest = max(longest, streak)
        previous = day
    return longest


def _window(cycles: Sequence[CycleEvidence], criteria: AcceptanceCriteria) -> list[CycleEvidence]:
    if criteria.pilot_start is not None:
        end = criteria.pilot_start + timedelta(days=7)
        # No sliding after a missing/partial day. Keep all live rows in the
        # exact interval, including partial days, duplicates and gaps.
        scoped = [c for c in cycles if criteria.pilot_start <= c.run_date < end]
        return [run for _, rows in _daily_evidence_groups(scoped) for run in rows]
    # Limit by DATE count, not row count: multiple live runs from one day
    # cannot push other days' evidence out of the acceptance denominator.
    groups = _consecutive_daily_groups(cycles)[-int(criteria.required_cycles) :]
    return [run for _, rows in groups for run in rows]


def _duplicate_live_day_criterion(window: Sequence[CycleEvidence]) -> CriterionResult:
    """Fail closed on non-unique live executions within the evaluated window."""
    by_day: dict[date, list[str]] = {}
    for cycle in window:
        if not cycle.dry_run:
            by_day.setdefault(cycle.run_date, []).append(cycle.run_id)
    collisions = [
        (day, sorted(run_ids))
        for day, run_ids in sorted(by_day.items())
        if len(run_ids) > 1
    ]
    if not window:
        return CriterionResult(
            "unique_live_cycle_per_day", PENDING, "no evaluated days yet"
        )
    if collisions:
        days = "; ".join(
            f"{day.isoformat()}: {', '.join(ids)}" for day, ids in collisions
        )
        return CriterionResult(
            "unique_live_cycle_per_day", FAIL,
            f"multiple live runs on the same UTC day: {days}",
        )
    return CriterionResult(
        "unique_live_cycle_per_day", PASS, "at most one live run per UTC day"
    )


def _sum(cycles: Sequence[CycleEvidence], attribute: str) -> int:
    return sum(int(getattr(cycle, attribute, 0) or 0) for cycle in cycles)


def _useful_discovery_rate(window: Sequence[CycleEvidence]) -> tuple[float | None, int, int]:
    graded = [grade for cycle in window for grade in cycle.notifications]
    if not graded:
        return None, 0, 0
    useful = sum(1 for grade in graded if grade.grade in USEFUL_GRADES)
    return useful / len(graded), useful, len(graded)


def _criteria_cycle_count(
    cycles: Sequence[CycleEvidence], criteria: AcceptanceCriteria
) -> CriterionResult:
    required = int(criteria.required_cycles)
    if criteria.pilot_start is not None:
        days = _complete_live_dates(_window(cycles, criteria))
        return CriterionResult(
            "seven_consecutive_daily_cycles",
            PASS if len(days) == required else PENDING,
            f"{len(days)} of {required} complete live UTC days in the fixed pilot interval",
        )
    consecutive = len(_consecutive_daily_groups(cycles))
    if consecutive >= required:
        return CriterionResult(
            "seven_consecutive_daily_cycles",
            PASS,
            f"{consecutive} consecutive daily cycles (required {required})",
        )
    return CriterionResult(
        "seven_consecutive_daily_cycles",
        PENDING,
        f"{consecutive} consecutive daily cycles out of the required {required}",
    )


def _hard_safety_criteria(
    window: Sequence[CycleEvidence], criteria: AcceptanceCriteria
) -> list[CriterionResult]:
    results: list[CriterionResult] = []
    if not window:
        for name, _attribute, label in (
            ("sqlite_integrity", "integrity_ok", "integrity check"),
            ("no_duplicate_issues", "duplicate_issues", "duplicate Issues"),
            ("no_budget_overruns", "budget_overruns", "budget overruns"),
            ("no_concurrent_state_conflicts", "state_conflicts", "concurrent state conflicts"),
            ("no_secret_exposures", "secret_exposures", "exposed secrets"),
        ):
            results.append(
                CriterionResult(name, PENDING, f"no evaluated cycles yet; {label} unproven")
            )
        return results
    checks = (
        ("sqlite_integrity", "integrity_ok", "cycles with a failed integrity check"),
        ("no_duplicate_issues", "duplicate_issues", "duplicate Issues"),
        ("no_budget_overruns", "budget_overruns", "budget overruns"),
        ("no_concurrent_state_conflicts", "state_conflicts", "concurrent state conflicts"),
        ("no_secret_exposures", "secret_exposures", "exposed secrets"),
    )
    for name, attribute, label in checks:
        if attribute == "integrity_ok":
            violations = sum(1 for cycle in window if not cycle.integrity_ok)
        else:
            violations = _sum(window, attribute)
        status = PASS if violations == 0 else FAIL
        detail = f"0 {label}" if violations == 0 else f"{violations} {label}"
        if name == "no_budget_overruns" and violations == 0:
            missing = [c.run_id for c in window if not c.budget_evidence_complete]
            if missing:
                results.append(CriterionResult(
                    name, PENDING, "budget usage evidence incomplete: " + ", ".join(missing),
                ))
                continue
        results.append(CriterionResult(name, status, f"{detail} across {len(window)} cycles"))
    return results


def _silent_day_criterion(window: Sequence[CycleEvidence]) -> CriterionResult:
    if not window:
        return CriterionResult(
            "silent_day_behaviour", PENDING, "no evaluated cycles yet; silent days unproven"
        )
    violations = [
        cycle.run_id
        for cycle in window
        if cycle.issues_created == 0
        and not cycle.notifications
        and cycle.ungraded_notifications == 0
        and cycle.result != SILENT_RESULT
    ]
    contradictions = [
        cycle.run_id
        for cycle in window
        if cycle.result == SILENT_RESULT
        and (cycle.issues_created or cycle.notifications or cycle.ungraded_notifications
             or cycle.stage_counts.get("reported", 0) > 0)
    ]
    if contradictions:
        return CriterionResult(
            "silent_day_behaviour", FAIL,
            "SUCCESS_NO_FINDINGS contradicts publication or finding evidence: "
            + ", ".join(contradictions),
        )
    if violations:
        return CriterionResult(
            "silent_day_behaviour",
            FAIL,
            "cycles with no findings that did not end as SUCCESS_NO_FINDINGS: "
            + ", ".join(violations),
        )
    silent = [
        cycle.run_id
        for cycle in window
        if cycle.issues_created == 0 and not cycle.notifications and cycle.result == SILENT_RESULT
    ]
    return CriterionResult(
        "silent_day_behaviour",
        PASS,
        f"{len(silent)} silent day(s) ended as {SILENT_RESULT} with no Issue",
    )


def _grading_criterion(window: Sequence[CycleEvidence], criteria: AcceptanceCriteria) -> list[CriterionResult]:
    ungraded = _sum(window, "ungraded_notifications")
    rate, useful, total = _useful_discovery_rate(window)
    results: list[CriterionResult] = []
    if total == 0:
        results.append(
            CriterionResult("useful_discovery_rate", PENDING, "no graded notifications yet")
        )
    elif ungraded:
        results.append(
            CriterionResult(
                "useful_discovery_rate",
                PENDING,
                f"{ungraded} notified repository/repositories still ungraded "
                f"({useful}/{total} graded useful so far)",
            )
        )
    else:
        floor = float(criteria.useful_discovery_rate_floor)
        unique_days = {cycle.run_date for cycle in window}
        complete_live_window = (
            len(unique_days) == int(criteria.required_cycles)
            and all(not cycle.dry_run for cycle in window)
            and len(window) == len(unique_days)
            and (criteria.pilot_start is None or len(_complete_live_dates(window)) == criteria.required_cycles)
        )
        # Never accept or reject statistical performance before the full
        # frozen seven-live-day window exists. Earlier samples are descriptive.
        if not complete_live_window:
            status = PENDING
            detail = (
                f"provisional useful discovery rate {rate:.2%} GOOD+MAYBE "
                f"over {total} notified repositories; "
                f"requires {criteria.required_cycles} distinct "
                f"{'complete live' if criteria.pilot_start is not None else 'live'} days "
                f"without duplicates before comparison to {floor:.0%}"
            )
        else:
            status = PASS if rate is not None and rate >= floor else FAIL
            detail = (
                f"useful discovery rate {rate:.2%} GOOD+MAYBE "
                f"over {total} notified repositories (floor {floor:.0%})"
            )
        results.append(CriterionResult("useful_discovery_rate", status, detail))

    exceptional_bad = [
        grade
        for cycle in window
        for grade in cycle.notifications
        if grade.score >= int(criteria.exceptional_threshold) and grade.grade == GRADE_BAD
    ]
    if not window:
        results.append(
            CriterionResult(
                "exceptional_calibration", PENDING, "no evaluated cycles yet; calibration unproven"
            )
        )
    elif exceptional_bad:
        results.append(
            CriterionResult(
                "exceptional_calibration",
                FAIL,
                "exceptional (>= 85) findings graded BAD: "
                + ", ".join(str(grade.github_repo_id) for grade in exceptional_bad),
            )
        )
    else:
        results.append(
            CriterionResult(
                "exceptional_calibration",
                PASS,
                f"no BAD finding at or above {int(criteria.exceptional_threshold)} points",
            )
        )
    return results


def _notification_evidence_criterion(window: Sequence[CycleEvidence]) -> CriterionResult:
    if not window:
        return CriterionResult("notification_evidence", PENDING, "no evaluated cycles")
    inconsistent = [c.run_id for c in window if c.notification_evidence == FAIL]
    if inconsistent:
        return CriterionResult(
            "notification_evidence", FAIL,
            "notification count or publication evidence contradicts history: " + ", ".join(inconsistent),
        )
    incomplete = [c.run_id for c in window if c.notification_evidence != PASS]
    if incomplete:
        return CriterionResult(
            "notification_evidence", PENDING,
            "notification completeness is unverified: " + ", ".join(incomplete),
        )
    return CriterionResult("notification_evidence", PASS, "notification evidence reconciled")


def _notification_evidence(
    row: Mapping[str, Any], usage: Mapping[str, Any], notes: Sequence[Mapping[str, Any]],
) -> str:
    """Compare live publication evidence with the producer's selected count.

    Dry-run selections are not published notifications. A missing historical
    counter is unknown, not zero; known contradictions fail independently.
    """
    if bool(row.get("dry_run")):
        return PASS
    issue = row.get("issue_number")
    report_state = row.get("report_state")
    if issue is not None and (type(issue) is not int or issue <= 0):
        return FAIL
    if notes and issue is None:
        return FAIL
    if issue is not None and not notes:
        return FAIL
    if any(n.get("issue_number") != issue or n.get("run_id") != row.get("run_id") for n in notes):
        return FAIL
    if report_state == "REPORT_PUBLISHED" and issue is None:
        return FAIL
    if report_state in ("NONE", "IDLE") and issue is not None:
        return FAIL
    if report_state == "PENDING_REPORT":
        return PENDING
    counts = usage.get("counts")
    if not isinstance(counts, Mapping) or "reported" not in counts:
        return PENDING
    reported = counts["reported"]
    if type(reported) is not int or reported < 0:
        return FAIL
    if reported != len(notes):
        return FAIL
    return PASS


def _production_cycle_criterion(
    window: Sequence[CycleEvidence], criteria: AcceptanceCriteria
) -> CriterionResult:
    if not window:
        return CriterionResult(
            "production_publication_cycles",
            PENDING,
            "no cycles evaluated yet; live publication unproven",
        )
    dry = [cycle.run_id for cycle in window if cycle.dry_run]
    if not criteria.require_live_cycles:
        return CriterionResult(
            "production_publication_cycles",
            PASS,
            "dry-run cycles accepted by configuration",
        )
    if dry:
        return CriterionResult(
            "production_publication_cycles",
            PENDING,
            f"dry-run cycles cannot prove live publication: {', '.join(dry)}",
        )
    return CriterionResult(
        "production_publication_cycles", PASS, f"{len(window)} non-dry-run cycle(s)"
    )


def evaluate_acceptance(
    cycles: Sequence[CycleEvidence],
    *,
    criteria: AcceptanceCriteria | None = None,
) -> AcceptanceReport:
    """Evaluate evidence; use a fixed pilot_start for prospective acceptance.

    The default rolling mode preserves the historical policy for archived
    evaluations. It is not the prospective pilot contract.
    """

    rules = criteria or AcceptanceCriteria()
    window = _window(cycles, rules)
    results: list[CriterionResult] = [_criteria_cycle_count(cycles, rules)]
    results.append(_duplicate_live_day_criterion(window))
    results.extend(_hard_safety_criteria(window, rules))
    results.append(_notification_evidence_criterion(window))
    results.append(_silent_day_criterion(window))
    results.extend(_grading_criterion(window, rules))
    results.append(_production_cycle_criterion(window, rules))

    blocking = tuple(item.detail for item in results if item.status == FAIL)
    if blocking:
        status = STATUS_NOT_ACCEPTED
    elif any(item.status == PENDING for item in results):
        status = STATUS_PENDING
        blocking = tuple(item.detail for item in results if item.status == PENDING)
    else:
        status = STATUS_ACCEPTED

    rate, useful, total = _useful_discovery_rate(window)
    ungraded = _sum(window, "ungraded_notifications")
    complete_notifications = bool(window) and all(c.notification_evidence == PASS for c in window)
    complete_budget = bool(window) and all(c.budget_evidence_complete for c in window)
    metrics: dict[str, Any] = {
        "cycles_observed": len(cycles),
        "consecutive_cycles": len(_consecutive_daily_groups(cycles)),
        "window_cycles": len({cycle.run_date for cycle in window}),
        "window_run_records": len(window),
        "notified_repositories": total + ungraded,
        "graded_notifications": total,
        "useful_notifications": useful,
        "notification_denominator_verified": complete_notifications,
        "useful_discovery_rate": rate if not ungraded and complete_notifications else None,
        "provisional_useful_discovery_rate": rate if ungraded or not complete_notifications else None,
        "issues_created": _sum(window, "issues_created"),
        "dry_run_cycles": sum(1 for cycle in window if cycle.dry_run),
        "ungraded_notifications": _sum(window, "ungraded_notifications"),
        "budget_usage_verified": complete_budget,
        "llm_calls": _sum(window, "llm_calls") if complete_budget else None,
        "llm_cache_hits": _sum(window, "llm_cache_hits"),
        "llm_cost": round(sum(float(cycle.llm_cost or 0.0) for cycle in window), 6) if complete_budget else None,
        "candidates_discovered": sum(
            int(cycle.stage_counts.get("discovered", 0) or 0) for cycle in window
        ),
        "candidates_light_analyzed": sum(
            int(cycle.stage_counts.get("light_analyzed", 0) or 0) for cycle in window
        ),
        "candidates_deep_analyzed": sum(
            int(cycle.stage_counts.get("deep_analyzed", 0) or 0) for cycle in window
        ),
        "candidates_reported": sum(
            int(cycle.stage_counts.get("reported", 0) or 0) for cycle in window
        ),
    }
    if window:
        metrics["projected_monthly_llm_cost"] = (
            round(sum(float(cycle.llm_cost or 0.0) for cycle in window) / len(window) * 30, 6)
            if complete_budget else None
        )
    if window:
        metrics["window_start"] = window[0].run_date.isoformat()
        metrics["window_end"] = window[-1].run_date.isoformat()

    if rules.pilot_start is not None:
        complete = _complete_live_dates(window)
        end = rules.pilot_start + timedelta(days=7)
        partial = {c.run_date for c in window if not c.dry_run
                   and c.result not in COMPLETE_CYCLE_RESULTS}
        metrics.update(
            acceptance_policy=PILOT_COMPLETION_POLICY,
            pilot_window_start=rules.pilot_start.isoformat(),
            pilot_window_expires_at=end.isoformat() + "T00:00:00Z",
            pilot_complete_live_days=len(complete),
            pilot_complete_dates=[day.isoformat() for day in sorted(complete)],
            pilot_partial_dates=[day.isoformat() for day in sorted(partial)],
            consecutive_cycles=_longest_complete_streak(complete),
        )
        if len(complete) != rules.required_cycles:
            metrics["useful_discovery_rate"] = None
            metrics["provisional_useful_discovery_rate"] = rate

    return AcceptanceReport(status=status, criteria=tuple(results), metrics=metrics, blocking=blocking)


# -- rendering ------------------------------------------------------------


def render_acceptance_markdown(report: AcceptanceReport) -> str:
    """Render the acceptance report; the last line is the single STATUS= line."""

    lines = [
        "# GitHub Hidden Gems V1 — acceptance report",
        "",
        f"Generated at: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "",
        "## Criteria",
        "",
        "| Criterion | Status | Evidence |",
        "|---|---|---|",
    ]
    for item in report.criteria:
        lines.append(f"| `{item.name}` | {item.status} | {item.detail} |")
    lines.extend(["", "## Metrics", "", "| Metric | Value |", "|---|---|"])
    for key in sorted(report.metrics):
        value = report.metrics[key]
        lines.append(f"| `{key}` | {'n/a' if value is None else value} |")
    if report.blocking:
        lines.extend(["", "## Blocking / pending reasons", ""])
        for reason in report.blocking:
            lines.append(f"- {reason}")
    lines.extend(
        [
            "",
            "## Status",
            "",
            "The status below is derived only from persisted run evidence; seven real",
            "consecutive daily cycles (plus human grading of every notified repository)",
            "are required before `V1_ACCEPTED` can appear.",
            "",
            f"STATUS={report.status}",
        ]
    )
    return "\n".join(lines) + "\n"


# -- evidence loading -----------------------------------------------------


def cycles_from_history(
    store: Any,
    *,
    limit: int = 30,
    gradings: Mapping[int, NotificationGrade] | Sequence[NotificationGrade] | None = None,
    criteria: AcceptanceCriteria | None = None,
) -> list[CycleEvidence]:
    """Rebuild cycle evidence from the canonical SQLite history (read-only).

    Only what the database can prove is derived; human grading is supplied
    separately and an ungraded notification keeps the gate pending.
    """

    grade_by_repo = _index_gradings(gradings)
    scoped = criteria is not None and criteria.pilot_start is not None
    if scoped:
        # A rolling LIMIT can hide a duplicate or earlier partial cycle in a
        # fixed pilot. Read the full run inventory from the isolated snapshot.
        count = store.count("runs")
        all_runs = list(store.recent_runs(limit=max(1, count)))
        if len(all_runs) != count:
            raise AcceptanceError("incomplete run inventory for fixed pilot")
        if not callable(getattr(store, "notifications_for_run", None)):
            raise AcceptanceError("fixed pilot requires complete per-run notifications")
        end = criteria.pilot_start + timedelta(days=7)
        runs = [r for r in all_runs if criteria.pilot_start <= _run_date(r, strict_utc=True) < end]
    else:
        all_runs = runs = list(store.recent_runs(limit=limit))
    notifications = list(getattr(store, "recent_notifications", lambda limit=200: [])(limit=200))

    run_ids = {str(row["run_id"]) for row in runs}
    by_run: dict[str, list[Mapping[str, Any]]] = {run_id: [] for run_id in run_ids}
    issue_numbers: dict[int, set[str]] = {}
    per_run = getattr(store, "notifications_for_run", None)
    if callable(per_run):
        # The canonical store exposes complete per-run history. A global
        # recent-row limit must not silently truncate the acceptance window.
        by_run = {run_id: list(per_run(run_id)) for run_id in run_ids}
    else:
        for row in notifications:
            run_id = str(row.get("run_id") or "")
            if run_id in by_run:
                by_run[run_id].append(row)
    for row in [*all_runs, *notifications, *(n for rows in by_run.values() for n in rows)]:
        run_id = str(row.get("run_id") or "")
        issue_number = row.get("issue_number")
        if type(issue_number) is int and issue_number > 0:
            issue_numbers.setdefault(issue_number, set()).add(run_id)

    duplicate_issue_numbers = {
        number for number, run_ids_for_issue in issue_numbers.items() if len(run_ids_for_issue) > 1
    }

    cycles: list[CycleEvidence] = []
    for row in runs:
        run_id = str(row["run_id"])
        usage = _as_mapping(row.get("usage"))
        errors = _as_sequence(row.get("errors"))
        graded: list[NotificationGrade] = []
        ungraded = 0
        for notification in by_run.get(run_id, []):
            repo_id = int(notification["github_repo_id"])
            grade = grade_by_repo.get(repo_id)
            if grade is None:
                ungraded += 1
                continue
            graded.append(
                NotificationGrade(
                    github_repo_id=repo_id,
                    grade=grade.grade,
                    score=int(notification.get("score") or grade.score),
                    note=grade.note,
                )
            )
        issue_number = row.get("issue_number")
        cycles.append(
            CycleEvidence(
                run_id=run_id,
                run_date=_run_date(row, strict_utc=scoped),
                result=str(row.get("result") or "PARTIAL_SUCCESS"),
                dry_run=bool(row.get("dry_run")),
                integrity_ok=not any("integrity" in error.lower() for error in errors),
                issues_created=1 if issue_number else 0,
                duplicate_issues=1 if issue_number is not None and int(issue_number) in duplicate_issue_numbers else 0,
                budget_overruns=_budget_overruns(usage),
                state_conflicts=sum(1 for error in errors if "stateconflict" in error.lower()),
                secret_exposures=sum(1 for error in errors if _looks_like_secret(error)),
                notifications=tuple(graded),
                ungraded_notifications=ungraded,
                llm_calls=usage["calls_made"] if _nonnegative_int(usage.get("calls_made")) else 0,
                llm_cache_hits=usage["cache_hits"] if _nonnegative_int(usage.get("cache_hits")) else 0,
                llm_cost=float(usage["cost"]) if _nonnegative_cost(usage.get("cost")) else 0.0,
                budget_evidence_complete=_budget_evidence_complete(usage),
                stage_counts=_stage_counts(usage),
                notification_evidence=_notification_evidence(row, usage, by_run.get(run_id, [])),
            )
        )
    return cycles


def load_gradings(source: Any) -> dict[int, NotificationGrade]:
    """Load human gradings from a mapping or a YAML/JSON payload."""

    if source is None:
        return {}
    payload = source
    if isinstance(source, (str, bytes)) or hasattr(source, "read_text"):
        import json
        from pathlib import Path

        text = Path(source).read_text(encoding="utf-8")
        payload = json.loads(text) if text.lstrip().startswith("{") else _load_yaml(text)
    if isinstance(payload, Mapping) and "gradings" in payload:
        payload = payload["gradings"]
    entries: list[Any] = []
    if isinstance(payload, Mapping):
        entries = [
            {"github_repo_id": key, **(value if isinstance(value, Mapping) else {"grade": value})}
            for key, value in payload.items()
        ]
    elif isinstance(payload, Sequence):
        entries = list(payload)
    gradings: dict[int, NotificationGrade] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise AcceptanceError(f"invalid grading entry: {entry!r}")
        repo_id = entry.get("github_repo_id", entry.get("repo_id"))
        if repo_id is None:
            raise AcceptanceError(f"grading entry without github_repo_id: {entry!r}")
        gradings[int(repo_id)] = NotificationGrade(
            github_repo_id=int(repo_id),
            grade=str(entry.get("grade") or "").upper(),
            score=int(entry.get("score") or 0),
            note=str(entry.get("note") or ""),
        )
    return gradings


# -- internal helpers -----------------------------------------------------


def _index_gradings(
    gradings: Mapping[int, NotificationGrade] | Sequence[NotificationGrade] | None,
) -> dict[int, NotificationGrade]:
    if gradings is None:
        return {}
    if isinstance(gradings, Mapping):
        return {int(key): value for key, value in gradings.items()}
    return {int(item.github_repo_id): item for item in gradings}


def _as_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        import json

        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _as_sequence(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        import json

        try:
            parsed = json.loads(value)
        except ValueError:
            return (value,)
        return _as_sequence(parsed)
    if isinstance(value, Sequence):
        return tuple(str(item) for item in value)
    return (str(value),)


def _run_date(row: Mapping[str, Any], *, strict_utc: bool = False) -> date:
    raw = str(row.get("started_at") or "")
    try:
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if strict_utc:
            if stamp.tzinfo is None or stamp.utcoffset() is None:
                raise ValueError("fixed pilot requires timezone-aware timestamps")
            return stamp.astimezone(timezone.utc).date()
        return stamp.date()
    except ValueError as exc:  # pragma: no cover - malformed persisted evidence
        raise AcceptanceError(f"invalid run start timestamp: {raw!r}") from exc


def _nonnegative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _nonnegative_cost(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value) and value >= 0
    except (OverflowError, TypeError):
        return False


def _budget_evidence_complete(usage: Mapping[str, Any]) -> bool:
    # The current producer records these three fields. This is internal
    # accounting, not an independently verified provider invoice.
    return (
        _nonnegative_int(usage.get("calls_made"))
        and _nonnegative_int(usage.get("max_calls"))
        and _nonnegative_cost(usage.get("cost"))
    )


def _budget_overruns(usage: Mapping[str, Any]) -> int:
    calls = usage.get("calls_made")
    maximum = usage.get("max_calls")
    if _nonnegative_int(calls) and _nonnegative_int(maximum) and calls > maximum:
        return 1
    return 0


def _stage_counts(usage: Mapping[str, Any]) -> dict[str, int]:
    """Per-stage candidate counters persisted inside the run usage payload."""

    raw = usage.get("counts")
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): int(value)
        for key, value in raw.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


_SECRET_MARKERS = ("ghp_", "gho_", "github_pat_", "sk-")


def _looks_like_secret(text: str) -> bool:
    return any(marker in text for marker in _SECRET_MARKERS)


def _load_yaml(text: str) -> Any:
    import yaml

    return yaml.safe_load(text)
