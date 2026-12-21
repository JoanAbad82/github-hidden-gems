# GitHub Hidden Gems V1

[![CI](https://github.com/JoanAbad82/github-hidden-gems/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/JoanAbad82/github-hidden-gems/actions/workflows/tests.yml)


Low-cost, GitHub-native discovery system that finds, scores, remembers
and reports **low-visibility but valuable** public repositories in four equally
weighted areas: AI/agents, automation, data extraction/analysis, and trading.
The guiding rule is **precision over recall**: no padding, no noise.

The frozen design (`SPEC_V1`) and the implementation plan live under
`docs/superpowers/`; the module contract is in
`docs/superpowers/contracts/v1-module-interfaces.md` and day-to-day operation is
documented in [docs/operations.md](docs/operations.md). Humans and agents should
use [docs/CANONICAL_SOURCES.md](docs/CANONICAL_SOURCES.md) to resolve authority
between current code/tests, contracts, validation evidence, historical plans, and research material.

## How it works

```
GitHub Actions (daily)
  → Discovery Engine (new / recently active / topic / intersection / 1-hop related)
  → Hard Filter (structured rejection codes, conservative about innovation)
  → Light Analyzer (README, tree, manifests, releases, activity — static reads only)
  → Relationship Explorer (exactly one hop)
  → Deep Analyzer (bounded static file selection, untrusted content)
  → optional DeepSeek enrichment (strict schema, cached, budgeted)
  → Hidden Gem Scorer (HIDDEN_GEM_SCORE_V1, 0-100)
  → SQLite history (canonical) → GitHub Issue (user-facing archive)
  → GitHub Notifications / email
```

External repository code is **never** cloned, installed, imported, built,
tested or executed. LLM analysis is optional: `LLM_ENABLED=false` keeps the
whole pipeline working.

## When not to use it

- It is **not** an exhaustive GitHub search or a general-purpose ranking tool:
  V1 covers only the four areas named above, and intentionally prefers precision
  over recall.
- It does **not** audit repository security, prove code correctness, verify
  runtime claims, or replace a human technical review before adoption. Scores
  reflect bounded static evidence, not an endorsement of third-party code.
- It does **not** discover repositories hosted only on GitLab or other forges.
  The command-line tool can run outside GitHub Actions, but discovery depends
  on the GitHub API.
- It is **not** a guaranteed real-time alerting service: runs are bounded by
  API budgets, may be rate-limited, and may correctly report no findings.

## Scoring

| Dimension | Max |
|---|---:|
| Thematic relevance | 20 |
| Technical quality / documentation | 20 |
| Recent activity | 20 |
| Low visibility | 15 |
| Novelty | 10 |
| Originality / usefulness | 10 |
| Thematic intersection | 5 |

Notification threshold `70` (`INTERESTING`), `85` (`EXCEPTIONAL`). Repositories
with 500–2,000 stars need `80`; above 2,000 stars they are not notifiable in
V1. A score-based update requires `+10` over the last notified score.
An eligible new release or a change in relevant content can also trigger an
update without a score increase if its fingerprint is not already covered.
At most one
Issue per run, up to 5 entries normally and 10 in absolute terms (positions 6–10
only when the score is at least 85).

## Quick start (offline)

GitHub Codespaces and compatible Dev Container clients can use the checked-in
`.devcontainer/devcontainer.json` to provision Python 3.11 and install the
project's development dependencies automatically.

```bash
python -m pip install -e ".[dev]"
hidden-gems validate-config --root .     # RESULT=CONFIG_VALID
hidden-gems migrate --root . --db state/history.sqlite3
hidden-gems db-check --root . --db state/history.sqlite3
python -m pytest -m "not live"
```

## Live operation

See [docs/operations.md](docs/operations.md) for secrets
(`GITHUB_TOKEN`, `DEEPSEEK_API_KEY`), the `Watch → Custom → Issues` email
setting, `NOTIFICATION_GITHUB_LOGIN`, dry-run/live modes, budget zones and
recovery procedures.

## Maintenance and contributions

The repository is owned by [@JoanAbad82](https://github.com/JoanAbad82) and is
maintained on a best-effort basis. No fixed release cadence, response time, or
support service-level agreement is promised. Reproducible bug reports and
focused pull requests are welcome under [CONTRIBUTING.md](CONTRIBUTING.md),
which defines evidence, tests, and review boundaries. Report security concerns
using [SECURITY.md](SECURITY.md); use the separate
[Research Intake](https://github.com/JoanAbad82/github-hidden-gems-research-intake)
for unverified hypotheses and adversarial research, with no automatic path to
production. For deployment and recovery procedures, see
[docs/operations.md](docs/operations.md).

## Validation gates

```bash
# controlled-live gate: forced dry run with reduced limits (30/10/3 seen-light-deep, 2 LLM calls)
hidden-gems run --root . --db state/history.sqlite3 --controlled-live

# seven-cycle acceptance gate (read-only; needs human gradings)
hidden-gems validation-status --root . --db state/history.sqlite3 \
  --gradings docs/validation/gradings.yml \
  --markdown docs/validation/v1-acceptance.md
```

The acceptance gate never fabricates cycles: it stays
`PENDING_MULTI_DAY_VALIDATION` until seven consecutive real daily runs exist and
every notified repository has been graded `GOOD`/`MAYBE`/`BAD`, with a Useful
Discovery Rate of at least 70%. Evidence so far is recorded in
[docs/validation/](docs/validation/).

Implementation is developed in an isolated worktree/branch and is validated
before any merge or push.

## Knowledge harvest

Selected repositories can be inspected with the separate bounded `KNOWLEDGE_HARVEST_V1` pipeline. It extracts evidence-backed engineering patterns and routes potential reuse as `APPLY`, `EXPERIMENT`, `WATCH`, or `DISCARD` opportunities without executing external code or changing `HIDDEN_GEM_SCORE_V1`.

See [docs/knowledge-harvest.md](docs/knowledge-harvest.md).

## Machine-readable / native agent surface

- `PROJECT_STATUS.json` exposes the current acceptance state, canonical sources, validation commands, research entry point, and production/research boundaries.
- `AGENT_TASKS.json` exposes the live agent-ready task surface and task contract.
- `.github/copilot-instructions.md` provides repository-wide GitHub Copilot instructions.
- `.github/instructions/` provides path-specific Copilot instructions.
- `.github/agents/` contains reusable specialist custom agents for falsification and evidence-boundary review.

**Reproducible evidence example:** [PR #33](https://github.com/JoanAbad82/github-hidden-gems/pull/33) provides a valid and an intentionally invalid `RUN_CANDIDATES_V1` fixture with focused schema tests. The merged PR and repository test files are evidence of a bounded implementation, not proof that every discovered repository or external agent has been validated. For current tasks see `AGENT_TASKS.json` and the linked Research Intake; always recheck the live issue state.

## License

Licensed under the [Apache License 2.0](LICENSE).
