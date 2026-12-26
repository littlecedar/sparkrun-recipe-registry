# Cutover Guide: Legacy Automation to `autofactory/`

> **Path note (2026-12-25):** the queue/board files referenced below (`mad-science/queue.json`,
> `queue.schema.json`, `QUEUE.md`, `REGISTER-DESIGN.md`, `STATUS.md`, `import-legacy-20261206.json`)
> were dispositioned out of `sparkrun-recipe-registry` and are archived byte-identically in
> `autofactory-temporal/docs/legacy/mad-science-queue/`. The paths and commands below are kept as
> the historical cutover record; read them against that archive.

> **Status 2026-12-05: complete, with the operator's override of step 5's one-week hold.** The
> head's `sparkrun-campaign.service` is gone (unit not-found, no process, no leases), the live
> production fence was re-applied into `autofactoryd` (`node-30`, `node-35`), and the legacy
> `campaign/` tree was deleted. `tools/fleet-fence.py`, `tools/queue-drip.py`,
> `tools/supply-watch.py` and the board's health chain read autofactoryd now. The one-time
> `import-legacy` command has since been retired; see Step 4. The steps below stay as the record
> of how the cutover was made.

The legacy `sparkrun-campaign.service` on head `.30` polled a head-local copy of `mad-science/queue.json` (archived in `autofactory-temporal/docs/legacy/mad-science-queue/queue.json`) and cannot see live updates. It may still act on that last copy, so it must be stopped rather than assumed harmless. Cutover also requires migrating active fences and backlog rows and validating the fully wired `autofactoryd` on a controlled item.

## Step 1: Stop and Remove Legacy Units and Editor Hooks (Urgent)

Stop the competing git writers first (especially `sparkrun-board-tick`, which commits to `main` every minute while the legacy register audit is red), then delete the installed unit files so nothing can re-enable them. No tracked copies of those units remain: the legacy `campaign/` and `tools/systemd/` trees were deleted with the cutover.

### On Workstation (`slopfarm`)
```bash
U="sparkrun-authoring.timer sparkrun-authoring.service sparkrun-board-tick.path \
   sparkrun-board-tick.timer sparkrun-board-tick.service sparkrun-campaign.service \
   sparkrun-register-publish.timer sparkrun-register-publish.service"
systemctl --user disable --now $U
(cd ~/.config/systemd/user && rm -f $U)
systemctl --user daemon-reload && systemctl --user reset-failed
```
Remove the in-editor `.omp/extensions/status-board-tick.ts` hook so interactive `omp` turns do not re-trigger `board-tick.py`.

### On Head `.30` (via SSH)
Remove `sparkrun-campaign.service`, its `.bak-*` copies and its `sparkrun-campaign.service.d/` drop-ins from `~/.config/systemd/user/`, then `daemon-reload` and `reset-failed` (stale `sparkrun-authoring` / `sparkrun-register-pull` records may linger there). Never remove `sparkrun-daemon-<binding>.service`: that is sparkrun's own API daemon, which `autofactory` preflight requires on every rank.

## Step 2: Clean Remaining `.sync-conflict-*` Copies

Verify no conflict copies (`*.sync-conflict-*`) remain at repo root or under `recipes/`, `mods/`, `tools/`, or `tests/` (excluding the single tracked `tests/test_qwen3_vl_embeddings.sync-conflict-*.py` fixture):
```bash
uv run python -B -m unittest tests.test_no_sync_conflict_copies
```
The legacy `campaign/` tree is gone; the guard walks the tracked tree. Compare each copy against its original and `HEAD` before deleting it: merge any line that is newer and still true, and drop the copy otherwise.

## Step 3: Reconcile & Migrate Active Production Fences

Inspect both legacy fence sources before enabling automated scheduling:
1. Workstation: `.local/fleet-leases.json`
2. Head `.30` (via SSH): `~/.campaign-state/fleet-leases.json` (and any `state.json` active leases)

Re-apply every active production fence into `autofactoryd` so fenced nodes are permanently protected from the first tick. Do not copy the example node IDs blindly; reconcile both sources and preserve the actual workload, reason, and exact node set:
```bash
./autofactory/bin/autofactory fleet fence node-30 node-35 \
  --workload production-autoresearch \
  --reason "Migrated legacy production fence"
```

## Step 4: One-Time Read-Only Backlog Import (Completed; `import-legacy` retired)

The one-time importer and its `autofactory import-legacy` CLI command were removed after the
cutover; the frozen receipt is `autofactory-temporal/docs/legacy/mad-science-queue/import-legacy-20261206.json`.
The historical invocation (dry-run first; imports open/backlogged rows and dependency edges from
`autofactory-temporal/docs/legacy/mad-science-queue/queue.json`, strictly read-only; skips closed
rows and recursive `ask-permit-park-*` noise) is kept as the record:
```bash
./autofactory/bin/autofactory import-legacy \
  --queue-json autofactory-temporal/docs/legacy/mad-science-queue/queue.json \
  --db ~/.local/share/autofactory/factory.db \
  --dry-run

./autofactory/bin/autofactory import-legacy \
  --queue-json autofactory-temporal/docs/legacy/mad-science-queue/queue.json \
  --db ~/.local/share/autofactory/factory.db
```

## Step 5: Single-Item Validation & Go-Live

1. Start `autofactoryd`; on a first run its scheduler starts paused, while a restart restores the last intentional state (paused, or running when recovery opened no gate). Do not resume it before all go-live checks pass.
2. Check `./autofactory/bin/autofactory status --json`: require `pipeline_ready: true`, an empty `missing_stage_handlers`, and `discovery_ready: true`. `serve` wires every stage through `autofactory/autofactory/runtime.py`; any item a previous daemon left `running` is paused behind an `unknown_exception` gate at startup.
3. Verify `./autofactory/bin/autofactory fleet probe` reports all six nodes, BeeGFS health, and migrated fences accurately; separately verify the head-side legacy service is disabled and no foreign production workload will be disturbed.
4. Only then enqueue one low-risk 1-node item, resume the scheduler, and walk it through `post_fit`, `asset_acquisition`, deterministic Performance Assessment, and `ship_or_retire` PR publication.
5. ~~Keep legacy `campaign/`, `tools/`, and `mad-science/` intact for historical provenance until at least one full week of clean PRs has landed through `autofactory/`.~~ The operator authorized removing `campaign/` immediately (2026-12-05); `tools/` and `mad-science/` stay.
