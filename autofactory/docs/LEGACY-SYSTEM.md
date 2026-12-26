# Legacy Automation System Audit

*Audit snapshot dated 2026-12-03. This document describes the legacy automation across `mad-science/`, `campaign/`, `tools/`, and `.omp/` as observed prior to the greenfield `autofactory/` rewrite.*

*Path note (2026-12-25): the `mad-science/` queue-era files (`queue.json`, `queue.schema.json`, `QUEUE.md`, `REGISTER-DESIGN.md`, `STATUS.md`, `import-legacy-20261206.json`) are now archived byte-identically in `autofactory-temporal/docs/legacy/mad-science-queue/`, `mad-science/MODEL-CENSUS-*.md` was split into lane READMEs and deleted, and `tools/task-queue.py` is deleted. Paths below name the 2026-12-03 tree.*

## Overview

The legacy research and production automation evolved organically across four repository directories and two hosts — the x86_64 workstation (`slopfarm`, holding git credentials and interactive sessions) and the WOPR head node (`.30`, driving the six-node DGX Spark cluster `.30`–`.35` over 200 GbE CX7 RoCE and BeeGFS). Over time, those pieces were wired together through cross-host file replication, git, SSH, seven user-level systemd units, and an in-editor `omp` extension.

Because cross-host file replication across active git worktrees repeatedly produced `.sync-conflict-*` copies, replication lag, and broken `.git/index` entries for every agent working in the repository — not only the factory — **the replication layer was retired on head `.30`**. Retiring it protected the repository from cross-host file corruption, but permanently severed the head-side `sparkrun-campaign.service` from live register (`mad-science/queue.json`) and recipe updates.

## Component Inventory

Line counts measured against the repository tree on 2026-12-03:

| Component | Location | Size | Host | Responsibility |
|---|---|---:|---|---|
| Task Register | `mad-science/queue.json`, `mad-science/queue.schema.json` (archived in `autofactory-temporal/docs/legacy/mad-science-queue/`), `tools/task-queue.py` (deleted) | 4,784 / 600 / 2,934 lines | Shared (worktree) | 10-state flat JSON work register, mirrored `blocks`/`blocked_by` edges, owner priority weight formula, owner questions (`ask`), ViBoard thread checks, repair and audit subcommands |
| Supply & Authoring Loop | `tools/supply-watch.py`, `tools/authoring-runner.py`, `campaign/systemd/sparkrun-authoring.{service,timer}` | 267 / 596 lines | Workstation | Promotes `backlogged` ideas to `authoring`, spawns concurrent `omp -p` turns directly inside the live shared worktree, runs `sparkrun recipe validate`, rebases/commits/pushes |
| Fleet Supervisor | `campaign/sparkrun_campaign/` (`director.py`, `worker.py`, `plan.py`, `state.py`, `leases.py`, `guardrails.py`, `evidence.py`, `fleet.py`), `campaign/systemd/sparkrun-campaign.service` | `director.py` 1,755 lines | Head `.30` | Polled a replicated `mad-science/queue.json` (severed once replication was retired on `.30`), tracked multi-rank leases in `.local/fleet-leases.json` / `~/.campaign-state/`, wrote register transitions to `.campaign-state/outbox/`, dispatched local workers over a Unix socket |
| Per-Arm Executor & Watchdog | `tools/run-arm.sh`, `tools/boot-watchdog.py`, `tools/engine-exit-capture.sh`, `tools/sparkrun-release-claims.py` | 1,937 / 1,117 / 271 lines | Head `.30` | Preflight checks (recipe leftovers, `docker port` + `ss`, `sparkrun daemon status`, dead-owner `operations.sqlite3` claim reconciliation, BeeGFS residency), launches `sparkrun run`, monitors liveness/stall/earlyoom, runs benchmarks, tears down and verifies all ranks |
| Evaluation & Drift Tools | `tools/eval-suite.py`, `quality-battery.py`, `needle-haystack.py`, `bfcl-eval.py`, `pooling-bench.py`, `decision-ladder.py`, `refresh-sweep.py`, `doc-census.py`, `push-gate.py` | Stdlib scripts | Head `.30` / Workstation | Lane-specific evaluation harnesses, nightly pin-drift reporting, derived documentation counts, pre-push gate |
| Cross-Host Git Bridge | `tools/register-publish.py`, `tools/register-pull.py`, `tools/systemd/sparkrun-register-{publish,pull}.{service,timer}` | 201 / 41 lines | Workstation (SSH to `.30`) | Polls JSON outbox operations from head `.30` over SSH, applies them to `origin/main:mad-science/queue.json` using a throwaway `GIT_INDEX_FILE` + `git commit-tree`, pushes directly to `origin/main`, mirrors head `health.json` |
| Status Board Automation | `tools/board-census.py`, `tools/board-render.py`, `tools/board-tick.py`, `tools/systemd/sparkrun-board-tick.{service,timer,path}`, `.omp/extensions/status-board-tick.ts` | `board-tick.py` 608 lines | Workstation | Renders `mad-science/STATUS.md` (frozen copy archived in `autofactory-temporal/docs/legacy/mad-science-queue/`) from census + register, commits directly in the live shared worktree, runs `doc-census.py --fix` on push-gate failure, spawns headless `omp` turns for stale summaries |
| Manual / Unautomated Stages | `.omp/skills/*` (19 `SKILL.md` skills), `mad-science/MODEL-CENSUS-*.md` (since split into lane READMEs and deleted), `mad-science/SESSION-RECORD.md` | `SESSION-RECORD.md` 17,628 lines | Ad-hoc sessions | Discovery (MCP queries), Fit Assessment, arm64 container builds and GHCR visibility verification, and Inclusion Assessment (root/lane `README.md` promotion vs `attic/` archival) were never automated as pipeline stages |

## Legacy Topology and Competing Writers

```mermaid
graph TD
  subgraph Workstation [Workstation: slopfarm with Git + Credentials]
    AT[sparkrun-authoring.timer] --> SW[supply-watch.py] --> AR[authoring-runner.py]
    AR -->|omp -p in live tree + git rebase/push| WT[(Shared Repo Worktree)]
    BT1[sparkrun-board-tick.timer + .path] --> BT[board-tick.py]
    EXT[.omp status-board-tick.ts] --> BT
    BT -->|git commit STATUS.md + push| WT
    RP[sparkrun-register-publish.timer] -->|throwaway GIT_INDEX_FILE + commit-tree| ORIGIN[(GitHub origin/main)]
    RPL[sparkrun-register-pull.timer] -->|git pull into shared tree| WT
    WT <-->|git push/pull races| ORIGIN
  end

  WT x--x|Replication retired on head: previously 4-5m lag + .sync-conflict-*| HWT[(Head .30 Worktree - no git, now stale)]
  RP <-->|SSH poll outbox/*.json + health.json| HSTATE[(Head .30 ~/.campaign-state)]

  subgraph Head [WOPR Head .30]
    CD[sparkrun-campaign.service] -->|reads stale queue.json| HWT
    CD -->|writes JSON ops| HSTATE
    CD -->|Unix socket| WK[Workers] --> RA[run-arm.sh + boot-watchdog.py]
    RA -->|sparkrun CLI + SSH| NODES[WOPR .30-.35 + BeeGFS]
  end
```

### Systemd Units and Trigger Overlap

Seven user systemd units plus one git-ignored editor extension interacted on the same repository files:

1. `campaign/systemd/sparkrun-campaign.service` (head `.30`): persistent `Type=simple` fleet supervisor reading `mad-science/queue.json` from the head checkout and emitting outbox files under `~/.campaign-state/outbox/`.
2. `campaign/systemd/sparkrun-authoring.{service,timer}` (workstation): periodic supply-promotion and `omp -p` recipe authoring inside the live checkout.
3. `tools/systemd/sparkrun-register-publish.{service,timer}` (workstation): drains head `.30` outbox operations directly onto `origin/main` via `git commit-tree` (note: the service header comment in `tools/systemd/sparkrun-register-publish.service:1-4` still claimed "the head commits, the workstation pushes" long after git was banned on head `.30` and replaced by the outbox protocol).
4. `tools/systemd/sparkrun-register-pull.{service,timer}` (workstation): pulls `origin/main` back into the workstation worktree.
5. `tools/systemd/sparkrun-board-tick.{service,timer,path}` (workstation): fires both every 12 minutes (`OnCalendar=*:0/12`) and on `PathChanged=` for `mad-science/queue.json`, `~/.campaign-state/health.json`, and `.local/fleet-leases.json`.
6. `.omp/extensions/status-board-tick.ts` (workstation, git-ignored): in-editor hook invoking `board-tick.py` from interactive sessions, competing alongside the timer and `.path` units.

## Data Model and State Replication Fragility

### Overloaded 10-State Register

`mad-science/queue.schema.json` modeled ten states in one flat array inside `mad-science/queue.json`:

`backlogged`, `researching`, `authoring`, `queued`, `scheduled`, `running`, `blocked`, `ask`, `parking`, `done`.

A single JSON document simultaneously served as:
- A research backlog and authoring queue;
- A fleet execution schedule (`recipe`, `tp`, `window`, `job_id`, `env`);
- An owner Q&A inbox (`ask` rows linked to external ViBoard thread IDs `tN`);
- A parking/exception governance mechanism (`parking` requiring `--owner-approved`);
- An LLM-generated summary cache (`summary`, `summary_src`, `summary_at`).

Because every tool mutated the same 4,927-line JSON file through read-modify-write cycles guarded only by coarse compare-and-swap or local `flock`, concurrent writers on the workstation and head `.30` continuously collided.

### Cross-Host File Replication and Retirement

The legacy design kept `~/src/sparkrun-recipe-registry` synchronized between `slopfarm` and head `.30` by file replication, with `**/.git` excluded on the head. In practice:
- Propagation lagged 4–5 minutes, causing the head campaign director to read stale register claims and leases.
- File versioning was disabled, so overwritten uncommitted edits were unrecoverable.
- Concurrent writes created `.sync-conflict-*` copies across watched directories (including six copies in `campaign/sparkrun_campaign/`, two at repo root `AGENTS.sync-conflict-*.md` / `README.sync-conflict-*.md` on 2026-12-03, and nine `queue.sync-conflict-*.json` copies on 2026-11-08). Because `.gitignore` ignored `**/*.sync-conflict-*` while `sparkrun` and GitHub workflows walked the working tree, conflict copies acted as live runnable recipes or duplicate workflows.
- Earlier `.git/index` sync left dangling blob references (`fatal: unable to read <blob>`).

Because these disruptions broke every agent operating in the repo, the replication layer was retired on head `.30`. Without it, head `.30`'s checkout froze in place and `sparkrun-campaign.service` could no longer observe new recipes, mods, benchmark profiles, or register updates.

## Case Study: The 2026-12-03 Register Audit-Failure Commit Loop

On 2026-12-03, three separate legacy flaws combined into a self-sustaining failure loop that wiped `mad-science/STATUS.md` and flooded `main` with automated error commits:

1. **Recursive `ask` generation**: Under `mad-science/queue.schema.json:520-523`, an `ask` row had a legal transition to `parking`, while the 2026-12-03 owner rule required an `ask` row for permission before parking any row. When automated failure handlers attempted to park stalled `ask` rows, they generated recursive rows — `ask-permit-park-ask-pin-cve-b-sglang-authoring`, `ask-permit-park-ask-pin-cve-c-vllm-authoring`, and `ask-permit-park-ask-campaign-mt-hy-mt3-30b-a3b` — none of which carried a ViBoard thread ID.
2. **Audit refusal**: `tools/task-queue.py audit` and `threads` rejected those six threadless open `ask` rows (7 violations total, printed verbatim in `mad-science/STATUS.md:10-16`), causing `tools/board-tick.py:469-474` to invoke `audit_tick()`.
3. **Unthrottled commit loop**: In `tools/board-tick.py:410-450`, `audit_tick()` rendered `audit_error_board(violations)` with a fresh `_Generated YYYY-MM-DD HH:MM ET_` header line on every tick, checked `git diff --quiet HEAD -- mad-science/STATUS.md` (which always detected the updated timestamp), committed `Publish the register audit failure (7 violation(s))`, and pushed straight to `origin/main`. Crucially, unlike the normal publish path (`tools/board-tick.py:523`), `audit_tick()` never updated `.local/board-inputs.json` (`write_input_state(inputs)`), so `changed_inputs()` remained non-empty on every subsequent timer, `.path`, or extension fire. The loop produced over 60 consecutive audit-failure commits directly on `main` (following an earlier bug that committed `Refresh the status board` every 60 seconds).

## Unautomated Pipeline Gaps

Even before the replication layer was retired, the legacy automation only covered authoring (`tools/authoring-runner.py`) and benchmark execution (`campaign/` + `tools/run-arm.sh`). Four critical lifecycle phases remained manual, ad-hoc agent sessions:

1. **Discovery**: Scanning Hugging Face, GitHub, and web search for new models, 4-bit quantizations, and runtime releases depended on manual operator prompts.
2. **Fit Assessment**: Checking exact checkpoint sizes (`model.safetensors.index.json`), license/gating rules, and 1–4 DGX Spark memory budgets had no structured stage or gate.
3. **Asset Acquisition & Container Builds**: Downloading weights to BeeGFS, building arm64 images on WOPR nodes, resolving index digests, and checking anonymous GHCR public visibility (`200` pull token) happened outside the factory loop.
4. **Inclusion Assessment**: Comparing receipts against shipped lane tables, updating root and lane `README.md` rows, or retiring negative arms to `attic/<lane>/` with manifests required manual sessions and direct commits on `main`.
