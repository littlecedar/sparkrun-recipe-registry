# Lessons Learned from the Legacy Automation

*Distilled from operational incidents and hardware-verified mechanisms across `mad-science/`, `campaign/`, `tools/`, and `tests/` as of 2026-12-03. Every lesson maps directly to a concrete `autofactory/` module and negative-control test.*

## What Went Right (Preserve and Reimplement Cleanly)

### 1. Evidence-Based Boot Watchdog (`tools/boot-watchdog.py`)

The legacy boot watchdog solved the `21e5ec6` defect class where `sparkrun`'s container keep-alive left `docker ps` reporting `Up` around a dead serving engine:

- **Three-way probe discrimination (`loading` vs `dead` vs `no_probe`)**: An SSH or `docker exec` failure produces `no_probe` and never increments the death counter or triggers `sparkrun stop`. Silence from a broken transport is never mistaken for a dead serve.
- **Arming guardrails**: Refuses to arm (exit 4, no stop path) if given a pre-prefixed `sparkrun_` task ID (preventing doubled `sparkrun_sparkrun_` lookups that once killed a healthy TP=4 load 120 s in at shard 13/128) or a container not running on the target node.
- **Serve-log gating for crash detection**: Arms the crash-edge detector only after `/tmp/sparkrun_serve.log` becomes non-empty, eliminating false-positive "serve death" kills when a short-lived `pre_exec` Python hook exits before the engine starts.
- **Two consecutive observed absences**: Rides out single transient `pgrep` misses across re-exec while stopping confirmed crashes in ~20 s (removing the old 1800 s `--grace` window that wasted 26–40 minutes per failed boot).
- **Inference-surface liveness (`--require-inference`)**: Verifies an authenticated `/v1/models` call plus a real 2xx probe against the engine's actual serving surface (`/v1/systemone` or `/v1/score` for decision models, never chat; `/v1/chat/completions`, `/v1/completions`, `/v1/embeddings`, or `/v1/rerank`), catching front-ends that bind `/health` ~90 s before the engine can answer.
- **Group-scoped stall detection**: Tracks all ranks in a multi-node lease with a 600 s window (4x worst healthy silence) across I/O, log growth, and a 128 MiB memory-delta floor so rank-0 quiet periods during TP=4 weight streaming never false-trigger.
- **Pre-stop log harvesting**: Captures `/tmp/sparkrun_serve.log` before issuing `sparkrun stop` because `--rm` containers destroy crash logs on exit.
- **Syslog `earlyoom` attribution**: Inspects `/var/log/syslog` (since `earlyoom` writes to syslog, not journald) for `sending SIGTERM to process` lines targeting the engine during the boot window, distinguishing `earlyoom` (`-m 4,1`) kills from unattributed SIGTERMs and kernel OOM kills.

### 2. Hardware Preflight, Claim Safety, and Host Guardrails

Hardware-verified checks from `tools/run-arm.sh`, `tools/sparkrun-release-claims.py`, and `campaign/sparkrun_campaign/{fleet,guardrails,leases}.py`:

- **Pinned-`$HOME` `sparkrun daemon status` JSON**: Verifies every target rank's daemon reports `"running": true` before launching.
- **Fail-closed `sparkrun` execution claim reconciliation (`operations.sqlite3`)**: Exited launchers can leave a `*` or `host:<ip>` row in `operations.sqlite3` that blocks every subsequent `sparkrun run` and `sparkrun stop`. Reconcile an owner (`sparkrun daemon resources reconcile <owner> --acknowledge-effects`) *only* when its Linux process identity (`pid`, `boot`, `created`) is provably dead; never touch a live or unreadable claim.
- **Port and host-socket collision checks**: Probing both `docker port` and `ss -ltn` catches non-container holders such as `beegfs-mgmtd` listening on `.30:8010`, preventing doomed launches before container startup.
- **BeeGFS `_netdev,nofail` snapshot verification**: Because a slow mount can present an empty `/cache` without throwing an OS error, preflight explicitly verifies `/mnt/beegfs/huggingface/hub` residency, `config.json`, and non-zero safetensors shards on target ranks.
- **Permanent production fences and `.30` memory-risk guardrails**: Permanent fences never expire, block all automated placement and manual takeovers, require `--force` + actor + reason for production removal, and record every action in an append-only audit log. Head `.30` remains a normal worker node for safe shapes while memory-risky 4+ rank shapes exclude `.30` by default unless waived in a named window with live `earlyoom` (non-dryrun) and negative `OOMScoreAdjust` proof on `ssh`, `NetworkManager`, `user@1000`, and BeeGFS units.
- **All-rank container reaping and verifying re-probe**: Teardown stops by bare task ID, sweeps containers carrying the matching `sparkrun.recipe` label across *all* leased ranks (never rank 0 only), and re-probes to confirm zero survivors before releasing the host.

### 3. Scientific Measurement Discipline

Rules codified in `mad-science/METHODOLOGY.md`, `campaign/sparkrun_campaign/evidence.py`, and `tools/eval-suite.py`:

- **Field-verified `measured` predicate**: Completion is decided strictly from parsed receipt fields (non-empty decoded cell rows, valid quality payloads, clean boot verdict), never from file existence or process exit code `0`.
- **Decode-row filtering (`is_context_prefill_phase == False`)**: Every benchmark cell emits both a context-prefill record and a decode record carrying `tg_throughput`; excluding prefill records prevents doubled cell counts and corrupted C1/TTFT medians.
- **Cold and warm working-condition passes**: Engine/kernel/row-cache warmup from a cold boot can masquerade as a recipe or cache-size effect; every benchmark runs cold, fixed explicit preheat, then warm on the same boot and stores both under `throughput.working_conditions` with warm primary.
- **Slot-grant enforcement**: Concurrency ladders refuse to run when engine slots are below the requested concurrency rung (e.g., llama.cpp `--parallel < 10` on a C10 ladder).
- **4096-token completion budgets and thinking-off defaults**: Prevents reasoning models from hitting short token caps and returning empty `content` that looks like a capability miss.
- **Lane-appropriate instruments**: Chat (`t/s`), pooling (`u/s` + dimension verification), decision (`req/s` + accuracy), and media task-rate harnesses each measure their native serving surface.

### 4. Dynamic Pull-Based Scheduling and Owner Priority Weighting

- **Single shared queue over static slices**: The 2026-11-04 campaign stranded 2.02 node-hours when a statically sliced peer finished early while another node ran a 132-minute tail arm. Pulling the next runnable item dynamically whenever a slot frees eliminates slice stranding.
- **Priority tiers + transitive unblocking weight**: Ranking items by priority-model tier first and `weight = estimate_h - sum(estimate_h of transitively blocked items)` ascending naturally floats unblocking work to the front of the queue.

### 5. Negative-Control Testing and Public-Repo Hygiene

- **Every guard proves it can fail**: Repository tests pair every invariant with a negative-control test injecting the exact defect the guard prevents.
- **Public-repo address and package hygiene**: `tests/test_tracked_address_hygiene.py` catches RFC1918 IP literals, cluster hostnames, and wrong-head prose assertions; anonymous GHCR pull-token checks (`HTTP 200` with no credentials) guarantee published containers are genuinely public rather than `internal`.

---

## What Went Wrong (Root Causes Eliminated)

### 1. Git and Cross-Host File Replication Used as a Live Distributed Database

Using tracked files (`mad-science/queue.json`, `mad-science/STATUS.md`; both archived as frozen copies in `autofactory-temporal/docs/legacy/mad-science-queue/` on 2026-12-25) and replicated dotfiles (`.local/fleet-leases.json`) as operational mutable state across hosts caused 4–5 minute replication lag, `.sync-conflict-*` corruption in runnable directories, broken `.git/index` entries, and an SSH outbox bridge (`register-publish.py`) that still drifted from the live worktree. Because cross-host replication broke every agent in the repository, it had to be retired on head `.30`, severing the legacy campaign daemon completely.

### 2. Competing Git Writers and Infinite Commit Loops

`authoring-runner.py` (rebasing and pushing inside the live worktree), `board-tick.py` (triggered by a systemd timer, a `.path` unit, and an `.omp` editor extension), `register-publish.py` (`git commit-tree` straight to `origin/main`), and `register-pull.py` raced on one branch. When `board-tick.py`'s `audit_tick()` wrote fresh timestamps into `STATUS.md` without recording input state, a broken audit generated 60+ consecutive `Publish the register audit failure` commits directly on `main`.

### 3. Overloaded 10-State Flat Schema and Recursive Escalation Deadlocks

Combining work items, owner questions (`ask`), parking governance, recipes, leases, windows, and LLM summaries inside one JSON array let automated handlers spawn `ask-permit-park-ask-*` rows (an ask to park an ask) without ViBoard thread IDs, which tripped `task-queue.py audit` and blanked the status board.

### 4. Confused Agents via Context Bloat and Unstructured I/O

`authoring-runner.py` invoked `omp -p` directly inside the repo root without `--no-context-files`, `--no-extensions`, `--mode=json`, or `--max-cost`. Agents ingested tens of thousands of tokens of layered, self-contradictory prose (for example, the 2026-12-03 `mad-science/AGENTS.md:215` noted *"The digest's entry calling the shared HF cache stale is itself stale"* — that line was trimmed in the 2026-12-25 disposition and the stale-claims list now lives in [`../../mad-science/AGENTS.md`](../../mad-science/AGENTS.md)), returned paths scraped via `DONE <path>` stdout text, and passed a loose token-overlap check that let a CVE task queue an unrelated 1.7B smoke arm.

### 5. Incomplete Pipeline and Bash Monolith

Discovery, Fit Assessment, Container Builds, and Inclusion Assessment sat outside the automated loop. Meanwhile `tools/run-arm.sh` grew to 1,937 lines of bash with `sed`-based YAML parsing, hardcoded `red@` SSH user and `$HOME/src/sparkrun-recipe-registry` paths, and logic duplicated across `campaign/` and `tools/`.

### 6. Observability Waste and Documentation Drift

Hourly LLM board ticks once consumed 4.61 M tokens/day; `mad-science/SESSION-RECORD.md` grew to 17,628 lines; and systemd unit comments drifted out of sync with the scripts they invoked (`sparkrun-register-publish.service` still documented head-side git commits after git was banned on head `.30`).

---

## Traceability Matrix to `autofactory/`

| Legacy Pain Point or Invariant | `autofactory/` Architectural Fix | Owning Module(s) | Negative-Control Verification |
|---|---|---|---|
| Cross-host file replication + git as live mutable DB | Single ACID SQLite WAL store outside the repo (`~/.local/share/autofactory/factory.db`); zero replication dependency; zero status ticks committed to git | `config.py`, `db.py` | `test_config.py` (refuses `state_dir` / `fleet.toml` inside repo), `test_db.py` (WAL + atomic rollback) |
| Head vs workstation split-brain & stale head checkout | Single workstation control plane (`autofactoryd`) + per-run `tar`-over-SSH bundle staging to `~/.local/share/autofactory-stage/<run-id>/` and guaranteed remote cleanup | `config.py`, `ssh.py`, `executor.py` | `test_config.py` (refuses a repo path as `remote_stage_dir`), `test_executor.py` (head-repo-path refusal, unmerged shared-mod override) |
| Competing git writers & shared-tree rebases | Isolated disposable clones (`git clone --no-hardlinks`) per work item; feature branches `autofactory/<item-id>` + GitHub PRs gated by `gate.yml` | `workspace.py`, `pipeline/inclusion.py` | `test_workspace.py` (primary tree untouched, tracked-IP leak refusal) |
| Recursive `ask-permit-park-ask-*` deadlocks | Dedicated `gates` table isolated from `items` and `dependencies`, backed by SQLite triggers and partial unique unresolved index | `db.py`, `models.py` | `test_db.py` (recursive gate rejection at API + raw SQL, unresolved pending/deferred gate blocks progress) |
| Confused agents & runaway spend | Fresh stage-scoped `omp -p --mode=json --no-context-files --no-extensions --no-skills --tools <allowlist> --max-cost --max-time` with compact prompts and typed JSON schemas | `omp_runner.py`, `prompts/*.md`, `pipeline/*.py` | `test_omp_runner.py`, `test_pipeline.py` (malformed JSON, spec/model mismatch refusal) |
| Boot watchdog & `21e5ec6` / `earlyoom` invariants | Native Python watchdog preserving `no_probe`, serve-log gating, 2-absence floor, `--require-inference`, 600 s + 128 MiB multi-rank stall, pre-stop log harvest, syslog `earlyoom` | `watchdog.py` | `test_watchdog.py` (`no_probe`-as-death, `pre_exec` false-positive, earlyoom syslog, multi-rank stall controls) |
| Preflight, dead claims, fences, `.30` guardrails, all-rank reap | Native Python fleet prober, fail-closed dead-owner `operations.sqlite3` reconciliation, atomic SQLite multi-rank leases/fences with append-only `fence_audit_log`, `.30` waiver proof | `fleet.py`, `guardrails.py`, `leases.py`, `executor.py`, `db.py` | `test_db.py`, `test_fleet.py`, `test_leases.py`, `test_executor.py` (dead-vs-live claim, expired-unreaped host block, production fence `--force`, rank-0-only reap control) |
| Measurement traps & presence-only completion | Greenfield benchmark runners with `is_context_prefill_phase == False`, slot-grant check, 4096-token budget, two-pass cold/preheat/warm working conditions, and field-verified receipt predicate | `benchmarks/{throughput,eval_runner,pooling,decision,media,working_conditions,receipts}.py` | `test_benchmarks.py`, `test_receipts.py` (prefill misattribution, empty-ladder `rc=0`, slot-limited C10 controls, cold-only/missing-warm/order conflation) |
| Static-slice stranding & DAG cycles | Pull-based dynamic scheduler with owner priority weight and DB-trigger cycle prevention | `db.py`, `scheduler.py` | `test_db.py` (API + raw SQL trigger cycle controls), `test_scheduler.py` (static-slice stranding & gate bypass controls) |
| Untracked cluster addresses & public GHCR packages | Fail-closed untracked `~/.config/autofactory/fleet.toml` (zero hardcoded IPs), hygiene scanner, anonymous GHCR `200` pull-token check | `config.py`, `workspace.py`, `pipeline/preprod.py` | `test_config.py`, `tests/test_tracked_address_hygiene.py`, `test_pipeline.py` |
