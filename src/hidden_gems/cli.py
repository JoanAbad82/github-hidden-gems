"""Command line entry point.

Every command prints exactly one terminal `RESULT=<STATE>` line. Configuration
and integrity failures exit non-zero.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

from .common.logging import configure_logging
from .common.time import utcnow
from .config import ConfigError, load_config, resolve_llm_enabled
from .models import RunContext
from .orchestrator import run_pipeline
from .llm.base import DisabledLLMProvider
from .llm.cache import CachedLLMProvider
from .llm.deepseek import DeepSeekProvider
from .llm.validator import PROMPT_VERSION

NON_RETRYABLE_RESULTS = ("FAILED_INTEGRITY", "FAILED_CONFIGURATION")

#: Task 17 controlled-live gate: strictly lower limits than production
#: (SPEC_V1 section 3 budgets are the production maxima).
CONTROLLED_LIVE_LIMITS: dict[str, int] = {
    "max_raw_candidates": 30,
    "max_light_analysis": 10,
    "max_deep_analysis": 3,
    "max_llm_calls_per_run": 2,
}

#: Acceptance-gate exit codes (`hidden-gems validation-status`).
EXIT_BY_VALIDATION_STATUS = {
    "V1_ACCEPTED": 0,
    "V1_NOT_ACCEPTED": 1,
    "PENDING_MULTI_DAY_VALIDATION": 2,
}

RESULT_BY_VALIDATION_STATUS = {
    "V1_ACCEPTED": "VALIDATION_ACCEPTED",
    "V1_NOT_ACCEPTED": "VALIDATION_NOT_ACCEPTED",
    "PENDING_MULTI_DAY_VALIDATION": "VALIDATION_PENDING",
}


def _history_store():
    """Import the canonical SQLite store lazily (history owns that module)."""

    from .history.database import HistoryStore

    return HistoryStore


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hidden-gems", description="GitHub Hidden Gems V1")
    parser.add_argument("--root", default=".", help="project root containing config/ (default: .)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate-config", help="validate configuration and exit")
    _add_root(validate)

    migrate = subparsers.add_parser("migrate", help="create or migrate the SQLite history database")
    _add_root(migrate)
    migrate.add_argument("--db", dest="db_path", default=None, help="database path override")

    db_check = subparsers.add_parser("db-check", help="verify SQLite integrity")
    _add_root(db_check)
    db_check.add_argument("--db", dest="db_path", default=None, help="database path override")

    run = subparsers.add_parser("run", help="run one discovery cycle")
    _add_root(run)
    run.add_argument("--dry-run", action="store_true", help="never publish an Issue")
    run.add_argument(
        "--live",
        action="store_true",
        help="allow publication (requires GITHUB_REPOSITORY and a non-dry-run environment)",
    )
    run.add_argument("--db", dest="db_path", default=None, help="database path override")
    run.add_argument(
        "--llm",
        dest="llm",
        action="store_true",
        default=None,
        help="force semantic enrichment on (default: configuration)",
    )
    run.add_argument("--no-llm", dest="llm", action="store_false", help="disable semantic enrichment")
    run.add_argument(
        "--controlled-live",
        action="store_true",
        help=(
            "controlled-live gate: forced dry-run with reduced limits "
            f"({CONTROLLED_LIVE_LIMITS['max_raw_candidates']} seen / "
            f"{CONTROLLED_LIVE_LIMITS['max_light_analysis']} light / "
            f"{CONTROLLED_LIVE_LIMITS['max_deep_analysis']} deep / "
            f"{CONTROLLED_LIVE_LIMITS['max_llm_calls_per_run']} LLM calls)"
        ),
    )
    run.add_argument("--max-raw-candidates", type=int, default=None, help="lower the seen-repository budget")
    run.add_argument("--max-light", type=int, default=None, help="lower the light-analysis budget")
    run.add_argument("--max-deep", type=int, default=None, help="lower the deep-analysis budget")
    run.add_argument("--max-llm-calls", type=int, default=None, help="lower the LLM call budget")

    harvest = subparsers.add_parser(
        "harvest", help="extract reusable technical knowledge from selected public repositories"
    )
    _add_root(harvest)
    harvest.add_argument(
        "--repo",
        dest="repositories",
        action="append",
        default=[],
        help="public repository in owner/name form; repeat up to five times",
    )
    harvest.add_argument(
        "--from-artifacts",
        dest="from_artifacts",
        default=None,
        help="RUN_CANDIDATES_V1 candidates.json file or directory containing one",
    )
    harvest.add_argument(
        "--top",
        type=int,
        default=3,
        help="maximum selected repositories read from --from-artifacts (default: 3)",
    )
    harvest.add_argument(
        "--output",
        dest="output_path",
        default=None,
        help="output directory override",
    )

    plan_knowledge = subparsers.add_parser(
        "plan-knowledge",
        help="convert a knowledge harvest artifact into a deterministic transfer queue",
    )
    _add_root(plan_knowledge)
    plan_knowledge.add_argument(
        "--from-harvest",
        dest="from_harvest",
        required=True,
        help="knowledge_packets.json file or directory containing exactly one",
    )
    plan_knowledge.add_argument(
        "--output",
        dest="output_path",
        default=None,
        help="output directory override (default: transfer-plan beside source artifact)",
    )
    plan_knowledge.add_argument(
        "--target",
        dest="targets",
        action="append",
        default=[],
        help="limit the transfer plan to one target_project_id; repeat as needed",
    )

    fit_knowledge = subparsers.add_parser(
        "fit-knowledge",
        help="classify transfer opportunities against their target projects before implementation",
    )
    _add_root(fit_knowledge)
    fit_knowledge.add_argument(
        "--from-plan",
        dest="from_plan",
        required=True,
        help="knowledge_transfer_plan.json file or directory containing exactly one",
    )
    fit_knowledge.add_argument(
        "--output",
        dest="output_path",
        default=None,
        help="output directory override (default: target-fit beside transfer plan)",
    )
    fit_knowledge.add_argument(
        "--target",
        dest="targets",
        action="append",
        default=[],
        help="limit target-fit analysis to one target_project_id; repeat as needed",
    )

    queue_experiments = subparsers.add_parser(
        "queue-experiments",
        help="convert canonical target-fit output into deterministic bounded experiment specs",
    )
    _add_root(queue_experiments)
    queue_experiments.add_argument(
        "--from-plan",
        dest="from_plan",
        required=True,
        help="knowledge_transfer_plan.json file or directory containing exactly one",
    )
    queue_experiments.add_argument(
        "--from-fit",
        dest="from_fit",
        required=True,
        help="knowledge_target_fit.json file or directory containing exactly one",
    )
    queue_experiments.add_argument(
        "--output",
        dest="output_path",
        default=None,
        help="output directory override (default: experiment-queue beside target-fit)",
    )
    queue_experiments.add_argument(
        "--target",
        dest="targets",
        action="append",
        default=[],
        help="limit the queue to one target_project_id; repeat as needed",
    )
    queue_experiments.add_argument(
        "--opportunity",
        dest="opportunities",
        action="append",
        default=[],
        help="limit the queue to one KOP opportunity id; repeat as needed",
    )

    validation = subparsers.add_parser(
        "validation-status", help="evaluate the seven-cycle V1 acceptance gate (read-only)"
    )
    _add_root(validation)
    validation.add_argument("--db", dest="db_path", default=None, help="database path override")
    validation.add_argument(
        "--gradings",
        dest="gradings_path",
        default=None,
        help="YAML/JSON file with human GOOD/MAYBE/BAD gradings per notified repository",
    )
    validation.add_argument("--cycles", dest="cycles", type=int, default=7, help="required consecutive cycles")
    validation.add_argument("--pilot-start", default=None, metavar="YYYY-MM-DD",
                            help="start of the authorized fixed seven-day UTC pilot; partial results earn no day")
    validation.add_argument(
        "--markdown",
        dest="markdown_path",
        default=None,
        help="write the rendered acceptance report to this path",
    )
    return parser


def _add_root(subparser: argparse.ArgumentParser) -> None:
    subparser.add_argument(
        "--root",
        dest="sub_root",
        default=None,
        help="project root containing config/ (overrides the global --root)",
    )


def _want_dry_run(args: argparse.Namespace) -> bool:
    """Dry-run is the default. Publication needs an explicit --live and no DRY_RUN=true."""

    env_flag = os.environ.get("DRY_RUN", "").strip().lower() in {"1", "true", "yes", "on"}
    if env_flag or args.dry_run or getattr(args, "controlled_live", False):
        return True
    return not args.live


def apply_run_overrides(config, args: argparse.Namespace):
    """Apply reduced run budgets. An override may only lower a configured limit."""

    requested: dict[str, int] = {}
    if getattr(args, "controlled_live", False):
        requested.update(CONTROLLED_LIVE_LIMITS)
    for attribute, key in (
        ("max_raw_candidates", "max_raw_candidates"),
        ("max_light", "max_light_analysis"),
        ("max_deep", "max_deep_analysis"),
        ("max_llm_calls", "max_llm_calls_per_run"),
    ):
        value = getattr(args, attribute, None)
        if value is None:
            continue
        if int(value) < 0:
            raise ConfigError(f"--{attribute.replace('_', '-')} must not be negative")
        requested[key] = int(value)
    if not requested:
        return config

    budgets = dict(config.limits.run_budgets)
    llm = config.llm
    for key, value in requested.items():
        if key == "max_llm_calls_per_run":
            current = int(config.llm.max_llm_calls_per_run)
            if value > current:
                raise ConfigError(
                    f"max_llm_calls_per_run={value} may only lower the configured limit {current}"
                )
            llm = replace(llm, max_llm_calls_per_run=value)
            continue
        current = int(budgets.get(key, 0))
        if value > current:
            raise ConfigError(f"{key}={value} may only lower the configured limit {current}")
        budgets[key] = value

    if "max_deep_analysis" in budgets and "max_light_analysis" in budgets:
        if budgets["max_deep_analysis"] > budgets["max_light_analysis"]:
            raise ConfigError("max_deep_analysis must not exceed max_light_analysis")
    limits = replace(config.limits, run_budgets=budgets, llm=llm)
    return replace(config, limits=limits, llm=llm)


def resolve_root(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "sub_root", None) or args.root).resolve()


def resolve_db_path(config, args: argparse.Namespace) -> Path:
    override = getattr(args, "db_path", None) or os.environ.get("HIDDEN_GEMS_DB")
    if override:
        return Path(override).expanduser().resolve()
    return (Path(config.root) / "state" / config.state.database_filename).resolve()


def cmd_validate_config(args: argparse.Namespace) -> int:
    root = resolve_root(args)
    try:
        load_config(root)
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2
    print("RESULT=CONFIG_VALID")
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    try:
        config = load_config(resolve_root(args))
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2
    store = _history_store().open(resolve_db_path(config, args))
    try:
        store.migrate()
        if not store.integrity_check():
            print("RESULT=FAILED_INTEGRITY")
            return 3
    finally:
        store.close()
    print("RESULT=DB_MIGRATED")
    return 0


def cmd_db_check(args: argparse.Namespace) -> int:
    try:
        config = load_config(resolve_root(args))
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2
    path = resolve_db_path(config, args)
    if not path.exists():
        print("RESULT=FAILED_INTEGRITY")
        print(f"ERROR=database not found: {path}")
        return 3
    store = _history_store().open(path)
    try:
        healthy = store.integrity_check()
    finally:
        store.close()
    if not healthy:
        print("RESULT=FAILED_INTEGRITY")
        return 3
    print("RESULT=DB_VALID")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from .history.state_branch import StateIntegrityError

    try:
        config = load_config(resolve_root(args))
        config = apply_run_overrides(config, args)
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2

    store = _history_store().open(resolve_db_path(config, args))
    github = None
    try:
        store.migrate()
        if not store.integrity_check():
            print("RESULT=FAILED_INTEGRITY")
            return 3

        from .github.client import GitHubClient

        github = GitHubClient(config, os.environ.get("GITHUB_TOKEN"))
        dry_run = _want_dry_run(args)
        started_at = utcnow()
        if not dry_run:
            from .utc_live_guard import UTCWindowDenied, live_day_recorded

            # Recheck the actual start day after migration and any midnight rollover.
            try:
                if live_day_recorded(resolve_db_path(config, args), started_at):
                    print("RESULT=V1_LIVE_DAY_ALREADY_RECORDED")
                    return 3
            except UTCWindowDenied as exc:
                print(f"RESULT={exc}")
                return 3
        context = RunContext(
            run_id=f"RUN-{started_at.strftime('%Y%m%dT%H%M%SZ')}",
            started_at=started_at,
            dry_run=dry_run,
            config_version=config.config_version,
            score_version=config.scoring.score_version,
            prompt_version=PROMPT_VERSION,
        )
        if args.llm is None:
            # `LLM_ENABLED` is the documented/workflow variable; `--llm`/`--no-llm` win.
            enabled = resolve_llm_enabled(config, os.environ)
        else:
            enabled = bool(args.llm)
        llm = _build_llm(config, store, context, enabled)
        publisher = None
        if not dry_run:
            from .github.issues import GitHubIssuePublisher

            repository = os.environ.get("GITHUB_REPOSITORY")
            if not repository:
                print("RESULT=FAILED_CONFIGURATION")
                print("ERROR=GITHUB_REPOSITORY is required for a live run")
                return 2
            publisher = GitHubIssuePublisher(config, github, repository=repository)
        summary = run_pipeline(
            config, store, github, llm, context, publisher=publisher, llm_enabled=enabled
        )
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2
    except StateIntegrityError as exc:
        print("RESULT=FAILED_INTEGRITY")
        print(f"ERROR={type(exc).__name__}")
        return 3
    finally:
        if github is not None:
            github.close()
        store.close()

    if not getattr(summary, "dry_run", True):
        try:
            write_run_manifest(resolve_db_path(config, args), summary)
        except Exception as exc:
            print(f"ERROR=state_manifest_not_written:{type(exc).__name__}", file=sys.stderr)
            print("RESULT=FAILED_INTEGRITY")
            return 3

    print(f"RESULT={summary.result}")
    if summary.result in NON_RETRYABLE_RESULTS:
        return 2
    return 0


def write_run_manifest(db_path, summary, *, manifest_path=None):
    """Refresh `state_manifest.json` beside the database after a live run.

    Dry runs persist nothing, so they leave no manifest behind. The manifest
    holds only technical facts (schema version, hashes, run id, report state);
    it never contains secrets or report bodies.
    """

    if getattr(summary, "dry_run", True):
        return None
    from .history.state_branch import write_state_manifest

    if getattr(summary, "issue", None) is not None:
        report_state = "REPORT_PUBLISHED"
    elif getattr(summary, "report_fingerprint", None):
        report_state = "PENDING_REPORT"
    else:
        report_state = "IDLE"
    return write_state_manifest(
        Path(db_path),
        run_id=getattr(summary, "run_id", None),
        run_result=getattr(summary, "result", None),
        report_state=report_state,
        report_fingerprint=getattr(summary, "report_fingerprint", None),
        manifest_path=Path(manifest_path) if manifest_path is not None else None,
    )


def cmd_harvest(args: argparse.Namespace) -> int:
    """Extract bounded, machine-readable technical knowledge without executing external code."""

    try:
        config = load_config(resolve_root(args))
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2

    from .knowledge_harvest.experiment_queue import queue_from_artifacts
    from .knowledge_harvest.planner import plan_from_artifact
    from .knowledge_harvest.provider import KnowledgeDeepSeekProvider
    from .knowledge_harvest.runner import harvest_repositories, repositories_from_candidates
    from .knowledge_harvest.target_fit import (
        TargetFitDeepSeekProvider,
        fit_from_plan_artifact,
        target_registry,
    )
    from .github.client import GitHubClient
    from .llm.base import LLMBudget

    repositories = list(getattr(args, "repositories", []) or [])
    from_artifacts = getattr(args, "from_artifacts", None)
    top = max(1, min(5, int(getattr(args, "top", 3) or 3)))
    if from_artifacts:
        try:
            repositories.extend(repositories_from_candidates(from_artifacts, top=top))
        except Exception as exc:
            print("RESULT=FAILED_CONFIGURATION")
            print(f"ERROR=invalid candidates artifact: {type(exc).__name__}")
            return 2

    repositories = sorted({str(value).strip() for value in repositories if str(value).strip()})
    if not repositories:
        print("RESULT=FAILED_CONFIGURATION")
        print("ERROR=harvest needs at least one --repo or --from-artifacts")
        return 2
    if len(repositories) > 5:
        print("RESULT=FAILED_CONFIGURATION")
        print("ERROR=knowledge harvest is bounded to five repositories per run")
        return 2

    run_id = f"KH-{utcnow().strftime('%Y%m%dT%H%M%SZ')}"
    output = (
        Path(args.output_path).expanduser().resolve()
        if getattr(args, "output_path", None)
        else config.root / "artifacts" / "knowledge-harvest" / run_id
    )
    github = GitHubClient(config, os.environ.get("GITHUB_TOKEN"))
    retries = int(config.llm.max_retries_per_candidate) + 1
    registry = target_registry(config.root / "config" / "knowledge_targets.json")
    shared_budget = LLMBudget(
        max_calls=max(1, (len(repositories) + len(registry)) * retries),
        max_budget=float(config.llm.max_llm_budget_per_run),
    )
    provider = KnowledgeDeepSeekProvider(config, budget=shared_budget)
    fit_provider = None
    try:
        result = harvest_repositories(
            github=github,
            provider=provider,
            repositories=repositories,
            output_dir=output,
            run_id=run_id,
        )

        packets = result["packets"]
        opportunities = sum(len(packet.get("opportunities", [])) for packet in packets)
        print(f"KNOWLEDGE_PACKETS={len(packets)}")
        print(f"KNOWLEDGE_OPPORTUNITIES={opportunities}")
        print(f"KNOWLEDGE_OUTPUT={result['json_path']}")
        if not packets:
            print("RESULT=KNOWLEDGE_HARVEST_FAILED")
            return 1

        try:
            transfer = plan_from_artifact(
                result["json_path"],
                output_dir=output / "transfer-plan",
            )
        except Exception as exc:
            print(f"ERROR=knowledge transfer planning failed: {type(exc).__name__}:{exc}")
            print("RESULT=KNOWLEDGE_HARVEST_FAILED")
            return 1
        print(f"KNOWLEDGE_TRANSFER_PLAN={transfer['json_path']}")
        print(f"KNOWLEDGE_TRANSFER_PLAN_ID={transfer['plan']['plan_id']}")

        fit_errors = 0
        if int(transfer["plan"].get("opportunity_count", 0)) > 0:
            fit_provider = TargetFitDeepSeekProvider(config, budget=shared_budget)
            try:
                fitted = fit_from_plan_artifact(
                    config=config,
                    github=github,
                    provider=fit_provider,
                    source=transfer["json_path"],
                    output_dir=output / "target-fit",
                )
                fit = fitted["fit"]
                print(f"KNOWLEDGE_TARGET_FIT={fitted['json_path']}")
                print(f"KNOWLEDGE_TARGET_FIT_ID={fit['fit_id']}")
                print(f"KNOWLEDGE_TARGET_FIT_CLASSIFIED={fit['classified_count']}")
                for classification, count in sorted(fit["classification_counts"].items()):
                    print(f"KNOWLEDGE_TARGET_FIT_{classification}={count}")
                fit_errors = len(fit["errors"]) + max(
                    0,
                    int(fit["requested_count"]) - int(fit["classified_count"]),
                )
                if fit_errors == 0:
                    try:
                        queued = queue_from_artifacts(
                            plan_source=transfer["json_path"],
                            fit_source=fitted["json_path"],
                            output_dir=output / "experiment-queue",
                        )
                    except Exception as exc:
                        fit_errors = 1
                        print(
                            f"ERROR=experiment queue generation failed: "
                            f"{type(exc).__name__}:{exc}"
                        )
                    else:
                        print(f"KNOWLEDGE_EXPERIMENT_QUEUE={queued['json_path']}")
                        print(f"KNOWLEDGE_EXPERIMENT_QUEUE_ID={queued['queue']['queue_id']}")
                        print(
                            f"KNOWLEDGE_EXPERIMENT_QUEUE_READY="
                            f"{queued['queue']['experiment_count']}"
                        )
            except Exception as exc:
                fit_errors = 1
                print(f"ERROR=knowledge target-fit failed: {type(exc).__name__}:{exc}")

        total_errors = len(result["errors"]) + fit_errors
        if total_errors:
            if result["errors"]:
                print(f"KNOWLEDGE_ERRORS={len(result['errors'])}")
            if fit_errors:
                print(f"KNOWLEDGE_TARGET_FIT_ERRORS={fit_errors}")
            print("RESULT=KNOWLEDGE_HARVEST_PARTIAL")
            return 0
        print("RESULT=KNOWLEDGE_HARVEST_SUCCESS")
        return 0
    finally:
        if fit_provider is not None:
            fit_provider.close()
        provider.close()
        github.close()


def cmd_plan_knowledge(args: argparse.Namespace) -> int:
    """Turn harvested hypotheses into a deterministic target-oriented work queue."""

    from .knowledge_harvest.planner import plan_from_artifact

    try:
        result = plan_from_artifact(
            args.from_harvest,
            output_dir=getattr(args, "output_path", None),
            targets=getattr(args, "targets", None),
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR=invalid harvest artifact: {type(exc).__name__}:{exc}")
        return 2

    plan = result["plan"]
    print(f"TRANSFER_PLAN_ID={plan['plan_id']}")
    print(f"TRANSFER_OPPORTUNITIES={plan['opportunity_count']}")
    print(f"TRANSFER_TARGETS={plan['target_count']}")
    print(f"TRANSFER_OUTPUT={result['json_path']}")
    print("RESULT=KNOWLEDGE_TRANSFER_PLAN_SUCCESS")
    return 0


def cmd_fit_knowledge(args: argparse.Namespace) -> int:
    """Run the bounded semantic target-fit gate without modifying target projects."""

    try:
        config = load_config(resolve_root(args))
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2

    from .github.client import GitHubClient
    from .knowledge_harvest.target_fit import (
        TargetFitDeepSeekProvider,
        fit_from_plan_artifact,
        load_transfer_plan,
        target_registry,
    )
    from .llm.base import LLMBudget

    try:
        _, plan = load_transfer_plan(args.from_plan)
    except Exception as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR=invalid transfer plan: {type(exc).__name__}:{exc}")
        return 2

    requested_targets = {
        str(value).strip()
        for value in (getattr(args, "targets", []) or [])
        if str(value).strip()
    }
    registry = target_registry(config.root / "config" / "knowledge_targets.json")
    plan_targets = {
        str(item.get("target_project_id") or "")
        for item in plan.get("opportunities", [])
        if isinstance(item, dict) and item.get("target_project_id")
    }
    selected_targets = (
        plan_targets & requested_targets
        if requested_targets
        else plan_targets
    )
    unknown = sorted(selected_targets - set(registry))
    if unknown:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR=unknown target_project_id: {', '.join(unknown)}")
        return 2
    if not selected_targets:
        print("RESULT=FAILED_CONFIGURATION")
        print("ERROR=no target opportunities selected")
        return 2

    retries = int(config.llm.max_retries_per_candidate) + 1
    budget = LLMBudget(
        max_calls=max(1, len(selected_targets) * retries),
        max_budget=float(config.llm.max_llm_budget_per_run),
    )
    github = GitHubClient(config, os.environ.get("GITHUB_TOKEN"))
    provider = TargetFitDeepSeekProvider(config, budget=budget)
    try:
        result = fit_from_plan_artifact(
            config=config,
            github=github,
            provider=provider,
            source=args.from_plan,
            output_dir=getattr(args, "output_path", None),
            targets=sorted(selected_targets),
        )
    finally:
        provider.close()
        github.close()

    fit = result["fit"]
    print(f"TARGET_FIT_ID={fit['fit_id']}")
    print(f"TARGET_FIT_CLASSIFIED={fit['classified_count']}")
    print(f"TARGET_FIT_REQUESTED={fit['requested_count']}")
    for classification, count in sorted(fit["classification_counts"].items()):
        print(f"TARGET_FIT_{classification}={count}")
    print(f"TARGET_FIT_OUTPUT={result['json_path']}")
    if fit["classified_count"] == 0:
        print("RESULT=KNOWLEDGE_TARGET_FIT_FAILED")
        return 1
    if fit["errors"] or fit["classified_count"] != fit["requested_count"]:
        print(f"TARGET_FIT_ERRORS={len(fit['errors'])}")
        print("RESULT=KNOWLEDGE_TARGET_FIT_PARTIAL")
        return 0

    from .knowledge_harvest.experiment_queue import queue_from_artifacts

    try:
        queued = queue_from_artifacts(
            plan_source=args.from_plan,
            fit_source=result["json_path"],
            output_dir=result["json_path"].parent / "experiment-queue",
            targets=sorted(selected_targets),
        )
    except Exception as exc:
        print(f"ERROR=experiment queue generation failed: {type(exc).__name__}:{exc}")
        print("RESULT=KNOWLEDGE_TARGET_FIT_PARTIAL")
        return 0
    print(f"EXPERIMENT_QUEUE={queued['json_path']}")
    print(f"EXPERIMENT_QUEUE_ID={queued['queue']['queue_id']}")
    print(f"EXPERIMENT_QUEUE_READY={queued['queue']['experiment_count']}")
    print("RESULT=KNOWLEDGE_TARGET_FIT_SUCCESS")
    return 0


def cmd_queue_experiments(args: argparse.Namespace) -> int:
    """Build deterministic bounded experiment specs from canonical target-fit output."""

    from .knowledge_harvest.experiment_queue import queue_from_artifacts

    try:
        result = queue_from_artifacts(
            plan_source=args.from_plan,
            fit_source=args.from_fit,
            output_dir=getattr(args, "output_path", None),
            targets=getattr(args, "targets", None),
            opportunities=getattr(args, "opportunities", None),
        )
    except Exception as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR=invalid experiment queue inputs: {type(exc).__name__}:{exc}")
        return 2

    queue = result["queue"]
    print(f"EXPERIMENT_QUEUE_ID={queue['queue_id']}")
    print(f"EXPERIMENT_QUEUE_READY={queue['experiment_count']}")
    print(f"EXPERIMENT_QUEUE_DEFERRED={queue['deferred_count']}")
    print(f"EXPERIMENT_QUEUE_EXCLUDED={queue['excluded_count']}")
    print(f"EXPERIMENT_QUEUE_OUTPUT={result['json_path']}")
    print("RESULT=EXPERIMENT_QUEUE_SUCCESS")
    return 0


def cmd_validation_status(args: argparse.Namespace) -> int:
    """Evaluate the seven-cycle acceptance gate from persisted evidence only."""

    from .validation.acceptance import (
        AcceptanceCriteria,
        AcceptanceError,
        PILOT_NOT_BEFORE,
        cycles_from_history,
        evaluate_acceptance,
        load_gradings,
        render_acceptance_markdown,
    )

    try:
        config = load_config(resolve_root(args))
    except ConfigError as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR={exc}")
        return 2

    path = resolve_db_path(config, args)
    if not path.exists():
        print("RESULT=FAILED_INTEGRITY")
        print(f"ERROR=database not found: {path}")
        return 3

    gradings_path = getattr(args, "gradings_path", None)
    try:
        gradings = load_gradings(gradings_path) if gradings_path else {}
    except Exception as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR=invalid gradings file: {type(exc).__name__}")
        return 2

    raw_start = getattr(args, "pilot_start", None)
    try:
        if raw_start is None:
            rules = AcceptanceCriteria(required_cycles=max(1, int(getattr(args, "cycles", 7) or 7)))
        else:
            start = date.fromisoformat(raw_start)
            if start.isoformat() != raw_start:
                raise AcceptanceError("pilot-start must be YYYY-MM-DD (UTC)")
            rules = AcceptanceCriteria(required_cycles=getattr(args, "cycles", 7), pilot_start=start)
    except (ValueError, TypeError) as exc:
        print("RESULT=FAILED_CONFIGURATION")
        print(f"ERROR=invalid pilot contract: {exc}")
        return 2

    store = _history_store().open(path)
    try:
        if not store.integrity_check():
            print("RESULT=FAILED_INTEGRITY")
            return 3
        cycles = cycles_from_history(store, gradings=gradings, criteria=rules)
    except AcceptanceError as exc:
        print("RESULT=FAILED_INTEGRITY")
        print(f"ERROR=invalid acceptance evidence: {exc}")
        return 3
    finally:
        store.close()

    if rules.pilot_start is None and any(c.run_date >= PILOT_NOT_BEFORE for c in cycles):
        print("RESULT=FAILED_CONFIGURATION")
        print("ERROR=prospective history requires --pilot-start matching the authorized UTC window")
        return 2
    report = evaluate_acceptance(cycles, criteria=rules)
    markdown = render_acceptance_markdown(report)
    markdown_path = getattr(args, "markdown_path", None)
    if markdown_path:
        Path(markdown_path).expanduser().write_text(markdown, encoding="utf-8")

    metrics = report.metrics
    print(f"CYCLES_OBSERVED={metrics.get('cycles_observed', 0)}")
    print(f"CONSECUTIVE_CYCLES={metrics.get('consecutive_cycles', 0)}")
    rate = metrics.get("useful_discovery_rate")
    print(f"USEFUL_DISCOVERY_RATE={'n/a' if rate is None else f'{rate:.2%}'}")
    print(f"ISSUES_CREATED={metrics.get('issues_created', 0)}")
    for reason in report.blocking:
        print(f"REASON={reason}")
    print(f"STATUS={report.status}")
    print(f"RESULT={RESULT_BY_VALIDATION_STATUS.get(report.status, 'VALIDATION_PENDING')}")
    return EXIT_BY_VALIDATION_STATUS.get(report.status, 2)


def _build_llm(config, store, context: RunContext, enabled: bool):
    if not enabled:
        return DisabledLLMProvider()
    provider = DeepSeekProvider(config)
    return CachedLLMProvider(
        provider,
        store,
        run_id=context.run_id,
        model=config.llm.model,
        budget=provider.budget,
    )


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = _build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "validate-config": cmd_validate_config,
        "migrate": cmd_migrate,
        "db-check": cmd_db_check,
        "run": cmd_run,
        "harvest": cmd_harvest,
        "plan-knowledge": cmd_plan_knowledge,
        "fit-knowledge": cmd_fit_knowledge,
        "queue-experiments": cmd_queue_experiments,
        "validation-status": cmd_validation_status,
    }
    handler = handlers.get(args.command)
    if handler is None:  # pragma: no cover - argparse restricts commands
        parser.error(f"unknown command {args.command!r}")
        return 2
    return handler(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
