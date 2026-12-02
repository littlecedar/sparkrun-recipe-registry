# Campaign director — design

The campaign driver is the project's top priority because it gates every boot: a night that re-runs
an arm the tree already refused, or counts a dead arm as measured, spends node-hours and produces no
new number. This document is phase 1 of the driver epic — the design, the skeleton, and the
acceptance tests that can be decided without a fleet. Phase 2 is one unattended multi-arm campaign
that shows every checklist item on hardware; §Phase 2 names what that run must demonstrate.

## Name

`campaign/`, because "campaign" is already the noun this repository uses for a multi-arm
measurement run (`mad-science` windows, `.scratch/tp12-campaign/`, the receipts directories). The
package is `sparkrun_campaign` (importable; the distribution is `sparkrun-campaign`). Rejected:
`tools/driver.py` — `tools/` is stdlib-only by rule and must stay that way; `orchestrator/` — names
the scheduling mechanism rather than the thing being scheduled, and this tree already has
`sparkrun` for orchestration.

## Component split

| Module | Owns | Not its job |
|---|---|---|
| `protocol.py` | The director↔worker wire: message constructors, one-JSON-object-per-line framing, size limit | Campaign state (that is `state.py`) |
| `evidence.py` | The two evidence readers: the skip source (`metadata.measured_rejected`) and the receipt predicate (`ladder` / `accuracy_status` fields plus the cell table) | Deciding what to do about an arm |
| `state.py` | The persisted plan and per-arm records: atomic file writes, the single-director lock, lease/bookkeeping transitions | Which arm is next (that is `plan.py`) |
| `plan.py` | The two plan sources (manifest and register), plan order, the register client that claims and closes rows through the tool, and the pure placement function | Talking to a worker |
| `fleet.py` | Docker facts: which containers a recipe left on which hosts, and removal of only those | Knowing why it was asked |
| `leases.py` | The fleet lease ledger: one record per multi-rank claim (holder, every rank, expiry, proof), a permanent `fenced` list for a production serve's ranks, the legacy declared window read as a blanket hold, renewal and release | Deciding what to boot (that is `plan.py`) |
| `guardrails.py` | The head's lease-time proof: earlyoom's running argv, `OOMScoreAdjust` on ssh/NetworkManager/user@1000/BeeGFS, and the window's executable guard script (a mechanism check, not a process scan) | Placement (that is `plan.py`) |
| `director.py` | The service: prints the exclusions, claims the arm in the register before its lease, hands out leases, decides "measured" from receipts, reclaims dead leases, spawns workers, writes per-arm receipts | Running an arm |
| `worker.py` | One slot: poll, run `tools/run-arm.sh`, heartbeat the lease, report the return code | Interpreting the return code |
| `systemd/sparkrun-campaign.service` | Supervision on the head | Anything about a specific campaign |

The per-arm executor is **not** in this tree. `tools/run-arm.sh` already implements the readiness
loop that polls the watchdog, serve-log harvest, all-rank teardown and the `rc=6` leftover gate; a
Python reimplementation would be a second, unmeasured copy of the most expensive code in the
project.

## Why assignment is dynamic, not a slice

The 2026-11-04 campaign lost 2.02 node-hours because one node's share of the plan ended with a
132-minute arm while the other node sat idle with nothing queued. That is not an ordering problem —
no ordering fixes a static cut that cannot see its peer. The director therefore holds the whole
plan and hands the next pending arm to *whichever slot asks*: when a slot drains, its request is
served from the same queue, so a long tail cannot strand a node (`plan.next_assignment`). The
defect is kept as a negative control (`test_plan.NegativeControls`) so it cannot come back as a
"simplification".

Ordering is the manifest's order. A longest-first heuristic was considered and dropped: expected
durations are unknown for an arm that has never run, and a wrong guess reorders the plan for no
measurable gain. What is recorded when known is duration, in the receipt; re-ordering on it is a
later decision with data behind it rather than a guess in the first version.

A TP=2 arm takes two hosts in **one** lease: `run-arm.sh` is launched once with both, so one worker
owns the pair and there is no way for two workers to half-own an arm.

## Queue mode: the register as the plan source

A manifest lists the arms a session already decided on. The register (`mad-science/queue.json`,
protocol `mad-science/QUEUE.md`) lists the work the programme has not done yet, and a queue campaign
reads it instead: `serve --queue [path]` (`path` defaults to `mad-science/queue.json` under
`--repo-root`), mutually exclusive with `--manifest`. The owner's requirement is the reason — a
drained manifest must not leave a declared node idle while the register holds bootable work.

A row becomes an arm only when it is machine-runnable: `state == "queued"` plus the optional
`recipe` (a tracked `recipes/<lane>/<arm>.yaml`) and `tp` (1/2/4, equal to its `node_cost`). The arm
name is the recipe's basename, because that is what the receipt window and the skip source are keyed
on; `env` travels into the lease unchanged. Rows without those fields are authoring, docs or
analysis work and no scheduler may boot them.

A keyed arm declares `ARM_API_KEY_ENV: <NAME>` in its register row's `env` cell. The key itself
must be present in the campaign service's environment under that name, and must never be written
into the register, which is tracked. `tools/run-arm.sh` passes only the variable's name to
sparkrun through `--api-key-env`, so no secret reaches argv or a log.

Exclusions are named, never truncated:

| Row | Effect |
|---|---|
| `blocked` | `queue-skip: <row> (register state blocked)` — an external gate is not the campaign's to open |
| `running`, another session | skipped, naming `claimed_by` |
| `running`, this campaign's session id, arm already in this campaign | **offered** like a queued row: it is the in-flight arm a restart must finish, and the campaign's own lease/reap record is what makes re-assignment safe |
| `running`, this campaign's session id, no campaign state holds the arm | refused by name (`stale claim`): a row that claims this session id with no lease record behind it is a root that was lost, and adopting it would boot an arm nobody has verified stopped |
| `done` | skipped; if this campaign holds no measurement for that arm it is blocked, not booted |
| `blocked_by` not an explicit empty list | skipped by name (`queue-skip: <row> (blocked by <ids>)`): a live dependency edge holds the row whatever its `state`, and a missing mirror is not an edit that opens it |
| no `recipe`/`tp` | counted in one line (`authoring, not bootable`): most rows are prose work |
| `tp` > declared hosts | adopted, then recorded `unplaceable` (`unplaceable: <arm> (needs 4 ranks; campaign declares 2 hosts)`): the arm is in the plan, named, and never `pending` — a pending shape that can never fit holds `drained()` false and hid the register poll behind that gate (2026-11-21) |
| memory-risky shape with no room outside the excluded hosts | skipped by name (`queue-skip: <row> (memory-risky shape needs 6 ranks, 5 declared outside .30)`); the row stays queued, never narrowed onto the head — unless its own `allow_hosts`/`window` declaration waives the host, which then requires the lease-time proof (§The head is waivable…) |
| two rows naming one recipe | one arm: a `blocked` sibling, a live edge or another session's claim holds it by name (`queue-skip: <row> (recipe also named by sibling <id> is 'blocked')`), so a gated row protects the recipe; a **`done`** sibling does not hold — owner decision 2026-11-22: reuse is allowed, and the reuse row boots for **its own** receipt (the executor rotates the measured dir to `.prev-<HHMMSS>`, and the director refuses to adopt the sibling's receipt for a row that has never been attempted, printing `reuse: <arm> (<dir>) is <row>'s receipt`); two runnable rows are an ambiguity, named with both ids and skipped for that tick only, because the register has not said which row the numbers would close |

**The supervisor's own host gates, before any boot.** A queue campaign is the standing service, so
it assumes nothing about who else uses a node. Each check is read-only and fail-closed, and each
refusal is one journal line naming the host and the fact:

* **Any running container on the host.** `docker ps --format '{{.Names}}'` is read for every host
  that would be placed; a non-empty answer is `host-busy: <host> (<names>)` and the host is refused
  for this tick. A stopped leftover holds no memory (the reap path owns those), so `-a` is not
  read. A probe that cannot be taken is refused too, never read as empty. The probe is cached for
  `OCCUPANCY_TTL` (20 s) and re-taken only while a pending arm needs a host, so an idle queue does
  not ssh the fleet on every worker poll.
* **A fence record.** `.local/fleet-leases.json` `fenced` entries hold their hosts **by name and
  with no expiry** (`lease-held: <host> (fence: <reason> (fenced by … at …))`); only releasing the
  record opens the host. A fenced host is not even probed.
* **A live foreign lease or a declared window.** `lease-held: <host> (<lease|window verdict>)` —
  the same ledger reader a manual session uses. A fence is named ahead of a window when both hold
  the host, because the permanent reason is the one an operator must see.
* **A row that cannot state its cost.** A `queued` row with `estimate_h` absent, non-numeric or
  `<= 0` is `queue-skip: <row> (estimate_h … is not a positive number; a row without a cost is not
  scheduled)`. The register's own `validate` refuses such a row too; the supervisor does not trust
  the read.
* **The reserved hosts.** Queue mode refuses at start-up if the declared pool matches `.30` (the
  head) or `.35` (the owner's production tail): `SUPERVISOR_RESERVED_HOSTS` in `plan.py`. A manifest
  campaign is a session's own decision and keeps its separate exclusion and record-root gates.

A shape the campaign cannot hold is recorded, not waited on. Every plan build — `prepare`, and
each poll's `refresh` — runs `plan.unplaceable_reason` over the arms: a rank count above the
declared host set, or above the operator's `--max-nodes`, becomes `unplaceable` with the reason, a
receipt and one printed line, and never `pending`. Two things follow, and both were missing on
2026-11-21: the arm cannot hold `drained()` false (so `--once` exits and the exit report names it),
and the poll behind that gate is not the only thing that would ever have looked at the register
again. The status is terminal for the run and spends no retry budget — nothing was attempted — and
a later run with more hosts, or a looser ceiling, re-plans it to `pending` and prints `placeable:`.
`--max-nodes N` is the approval written down: it lands in `state.json`, a restart that omits the
flag keeps the stored ceiling, and the plan-build refusal is what makes it an approval rather than
a remembered one. The check runs before the record-host gate, so an arm that will never boot is
not refused for a boot it cannot make.

**Placement keeps the head available, never a rank.** `--exclude-host` (default `.30`; a placement
decision of the run, never a node role) sorts excluded hosts last in the free list, so a shape with
room on the safe hosts never takes the head whatever its `tp`, while a single-rank arm still uses
the head when it is the only host free. A hostname-declared set names the head through
`--exclude-host` / `$CAMPAIGN_EXCLUDE_HOSTS`, because a tracked default may not carry the head's
hostname (the address-hygiene gate); a risky row whose exclusion set matches **no** declared host
refuses the plan rather than sorting as if the head were absent — the guard must not look installed
while matching nothing. A **memory-risky** shape is declared by its row
(`memory_risky: true`, or `exclude_hosts` naming hosts for that arm) and, absent a declaration, by
its **rank count** — `nodes`, else `tp`, of four or more — or by `node_cost: quartet`; the
manifest loader asks that one function rather than re-deriving, so a `tp 2 x pp 3` entry with no
flag is six ranks and risky, not a pair. `tp` alone is the wrong lever in both directions: a
TP=2 x PP=3 six-node shape overruns while a ~20 GiB/rank quartet does not, so a `tp >= 4` test
passes the first and a `tp == 4` test misses it. A risky shape that cannot fit the declared hosts
outside the exclusion is refused in the table above; one that is only short on *free* safe hosts
waits rather than spill onto one, and is never truncated onto an excluded host. An explicit
`memory_risky: false` overrides the rank count and the cost fallback for a shape measured to fit.
The trigger and its hosts travel with the row into the state record (`memory_risky`,
`exclude_hosts`), so assignment reads the row's current declaration.

**The head is waivable only by the boot's own declaration, and only with proof.** Owner ruling
2026-11-11 (#2): `.30` may host a memory-risky shape only inside an explicitly declared window,
named per boot. The declaration is the row's (or manifest arm's) `allow_hosts` — the excluded hosts
this boot may take — together with `window`, the window's name; one without the other, or
`allow_hosts` on a shape not marked memory-risky, refuses the plan (`PlanError`, named). Even then
every safe host is tried first and a waived host takes only the ranks that do not fit (the head
stays last), and before the lease record exists the director proves the host's guardrails
(`guardrails.prove`): a **running** earlyoom whose argv quotes a non-zero memory and swap threshold
(`--dryrun` processes are skipped — `.30` carries two, measured 2026-11-11), `OOMScoreAdjust`
negative on `ssh.service`, `NetworkManager.service`, `user@1000.service`,
`beegfs-mgmtd.service`, `beegfs-meta.service` and `beegfs-storage.service` (`-900` and `-1000`
measured), and the window's guard script (`~/benchmarks/<window>/mem-guard.sh`) exists and is
executable. The guard must carry the boot's own task id, so it is armed by the executor after the
launch resolves the id and before readiness; lease-time proof therefore checks that the window can
arm one. A missing probe refuses with `PlanError` naming the host and the
check, and the arm is blocked: it is never placed silently and never retried onto another host.
Absent a declaration the exclusion is unchanged — `.30` is never chosen for a risky shape, and a
risky shape short on safe ranks waits.

**A rank that holds the campaign record is a second, different risk.** `--root` carries
`state.json`, its lock, the director socket and the receipts, so the host the director runs on is
also the host that would notice a dead rank: a six-rank shape over all six declared hosts
necessarily includes it, and if that node drops, the lease record and the service that would reap
the arm go with it. The gate is computed from the running host — `gethostname()` and the
interface addresses, never a tracked name, because the address-hygiene gate forbids the head's
hostname in tracked files — so it follows the service rather than a hardcoded `.30`. Plan time
(`serve`, `serve --dry-run` and `plan`) refuses, with `PlanError` and exit 2, every shape that
cannot be placed outside the record host: `nodes` greater than the declared hosts outside it. The
message names the host and both ways forward: run the director from a host that is not a rank —
`~/.config/sparkrun/clusters/WOPR.yaml` present there, else `tools/run-arm.sh` refuses it as a
launch host — and keep `--root` outside the rank set; or declare the risk with
`--accept-record-risk "<why>"`, which prints `record-risk-accepted:` and stores the text under
`record_risk` in `state.json`, so a later reader sees a risk that was chosen, not one the plan
missed. Without the flag the record host is also removed from the free hosts before placement
(`record-held:` says why), so a shape that could only fit by taking it waits instead of booting.
The rule is about the record, not the director: a record host declared away from this process
refuses the same way, and a `--root` on a mount served by a rank is **not** detected — the gate
knows the record host as the host running the director, and a real out-of-band record host is a
recorded gap, not built.

**The record is written at `--root` and nowhere else.** Nothing in the director copies `state.json`
into a receipt dir — `Campaign.save()` writes `self.path` — so a nested copy is an operator error,
not a code path: a run whose `--root` sits inside a receipts tree (or inside a previous window's
receipt dir) puts the record there and the next run nests one level deeper, which is how one
campaign root came to carry 40 byte-identical copies (2026-11-11). Keep `--root` outside
`--receipts-root`; `campaign/tests/test_state.py::RecordStaysAtTheRoot` pins that a second run over
the same root writes one file.

The owner's `.30` conditions are a **memory** guardrail (earlyoom, negative `OOMScoreAdjust`, the
window's guard script) and say nothing about record survival. A six-node boot on `.30` needs
both: the declared memory window with its lease-time proof, and this record-risk declaration.
One does not imply the other, and neither substitutes for the other.

**A manifest arm may declare `pp`.** Its rank count is `tp * pp`, so TP=2 × PP=3 is one six-rank
lease: the record carries `tp`=2, `pp`=3, `nodes`=6 and all six hosts, and `next_assignment` refuses
it when any rank is free for fewer than six. The register's `tp` stays in {1, 2, 4} and is not
widened — six ranks are a plan/manifest shape, and the register's `node_cost` vocabulary has no
six-node value.

**Ordering is the register's.** The plan is `tools/task-queue.py queue --json` in the order it
prints — tier, then weight ascending, then id, which is exactly what the weight is for: a row that
unblocks a chain floats. A guard in `tests/test_task_queue_tool.py` pins the machine read to the
human table, so the ordering has one implementation and no second copy to drift. Placement is still
`plan.next_assignment`, so the declared `--hosts` set is the whole node set and the director never
chooses nodes; what it discovers is *work*.

**The claim is the lock.** Before a lease exists, the director writes the claim through the same
tool: `task-queue.py update --id <row> --state running --claimed-by sparkrun-campaign:<campaign>
--job-id <arm>@<attempt>`. A running row names the literal job, and the sparkrun task id does not
exist until the launcher resolves it: the claim seeds it with the attempt's run id, and `_record_job`
upgrades it from the executor's `task-id.txt` (newer than the lease) once the launch names its
container. A worker can only launch from a lease, so no arm boots unclaimed, and the session id is
derived from the campaign name so the next life recognises its own claim. The claim re-reads the
row it is about to overwrite, because the plan was cached: the row must carry an explicit `state:
queued` (or this campaign's own `running` claim) and an explicit empty `blocked_by` list. A row a
peer flipped to `blocked`, or one given a blocking edge, refuses the lease; `blocked_by` is a
structural hold that `state` cannot open, and a missing mirror is not an edit that opens one. The
refusal blocks the arm, records it, and prints the disagreement with the cached record
(`queue-blocked: <arm> (<hold>; state.json had pending; the register wins)`). The row is read once
more between the claim and the lease, so a hold landing in that window wins too — a lease is the
only thing a worker launches from, so no boot has happened yet. The register is last-write-wins, so
a hold written after a lease exists cannot un-launch that boot; stopping a running arm is the
lease/reap path, not the register. At the end of the arm:

| Outcome | Register row |
|---|---|
| measured (from receipt fields, never the rc) | `--state done --evidence <measurement dir>` |
| failed | `--state queued` when the row carries no hold, `--notes` appended with `campaign: <reason>` — the row keeps its own justification text and no evidence pointer is invented; the transition clears `claimed_by`/`claimed_at` and `job_id`, so the row cannot be mistaken for a live claim. A `blocked` or `done` state that landed while the arm ran keeps its state and only gains the note: a human's hold outranks the campaign's wish to retry, and requeueing over it is what resurrected the SM121 rows three times on 2026-11-08 |
| blocked (leftover survivor, unverifiable host) | `--state blocked` plus the same note, because a human must look — and a blocked row must name its blocker, so the director first creates the human-intervention row (`add --state ask --id ask-campaign-<row> --title "Ask: human intervention for <arm> — <reason>" --blocks <row>`) and reuses the open one on a second settle instead of splitting the answer across two rows; a `done` ask is already answered, so the next block gets a numbered one. A `done` state already on the row is preserved, and the claim is cleared the same way |
| skipped (a citation records the negative) | `--state done --evidence "retired: <doc> (<verdict>)"` — the arm never ran here, and a pre-running row is only closable as a retirement, so `retired:` is what makes the skip an answer rather than a silent drop |
| claim refused by the tool | the arm is blocked in the campaign and no lease is issued; the row is left alone |

A tick is not all-or-nothing: a duplicate runnable pair, a non-runnable sibling, or a row naming a
recipe deleted from the tree skips only that recipe/arm, by name, while the rest of the register is
still adopted, reconciled and assigned. `RegisterError` is the only whole-look failure — the
register could not be read — and it alone prints the retry line; a `PlanError` is reported as the
plan defect it is, not as an unreadable file.

A claim that cannot be written is a refusal to boot, not a warning: two sessions on one arm is the
double-boot this project exists to prevent. The tool is the register's only writer (temp file +
`os.replace`), so the campaign never edits the JSON itself; a failed *close* is printed loudly and
the row may still read `running`, which is a queue-tool failure for a human, not a second boot.

**The lease is the claim for every multi-rank boot.** Owner ruling 2026-11-11 (#9): one lease
mechanism, not two. The ledger is `<repo-root>/.local/fleet-leases.json` — `.local/` because
syncthing shares it (a lock written under `.scratch/` never left its clone, measured 2026-10-30)
and it is git-ignored, so a claim carries no tracked address. One record names the holder, every
rank (one host per rank), the arm, the window, the proof lines and an expiry; writes take an
exclusive `flock` beside it and land through the state module's atomic `write_json`. The holder
names a session, not a claim: the id is the claim (holder, host set, window), so two workstreams
that pick one holder string coexist on disjoint ranks instead of the second write replacing the
first (measured 2026-11-11, `session:tp4-20261111`). A write never replaces a live claim it did
not create — overlapping ranks refuse with the holder, hosts and expiry, an identical re-write
refreshes its own record, and only an explicit `--takeover` supersedes, naming the replaced ids in
the new record's `note`; `--release` takes the record's id or the same holder and hosts and refuses
an ambiguous match by naming the candidates. The manual `director lease` path and the plan path
share one record-root rule: a lease whose ranks include the host holding the campaign record root
is refused unless `--accept-record-risk "<why>"` declares it, since the manual claim states its
ranks outright instead of being placed. The declaration is stored on the ledger record and shown
as `record-risk=` in `--list`, the same acceptance `state.json` carries under `record_risk` for a
campaign. The picker applies the placement rule too, because a manual claim states its ranks
instead of being placed: a shape with four or more ranks (one rank per host, so the host count is
the rank count; `--memory-risky` / `--no-memory-risky "<why>"` overrides) may not take an excluded
host without `--allow-host` naming **every** excluded rank it takes and a `--window` — otherwise
it exits 3 naming the hosts, the exclusion set and the three ways out. On a waiver the picker runs
`guardrails.prove` for each such host **before** the claim, prints `lease-proof: <host> <line>`,
and stores `memory_risky`, `allow_hosts`, `proof` and `memory_safe` (the operator's reason for
declaring a 4+ rank shape safe) on the record, shown by `--list` as `memory-risky=` / `allow=` /
`memory-safe=`. The ledger, not a journal, is the audit record. The director
is the writer for campaign boots — the record exists, and any rank is checked again, before the
state lease a worker can launch from — and a manual session uses the same code path:

```bash
cd <checkout>/campaign
uv run --frozen python -m sparkrun_campaign.director lease --hosts "$NODES" \
  --holder <session> --ttl 14400 --window <window-name>
#   --list, --release <id>; no --ttl refused: a claim that cannot expire is not a claim
#   a 4+ rank claim that takes an excluded host adds --allow-host <host> (proved first)
#   --fence <host>... --for <workload> --reason "<why>" holds hosts permanently;
#   --unfence <hosts> --reason "<why>" [--force] opens them
```

Another holder's live lease is honoured: its ranks are removed from the campaign's free list
before placement (`lease-held: <host> (lease <id> held by <holder>)`) and a shape that cannot fit
waits; a claim that appears between placement and the write refuses that arm's boot for the tick
(`lease-refused: …; not attempted`), never launches it. Single-rank boots take no record — the
ruling is about multi-machine boots — but they still do not land on a leased rank. A top-level
`fenced` list in the same ledger holds ranks **permanently** — a live production serve, not a
window — and is refused by every reader (`lease-held: <host> (fence: …)`) and by `acquire` even
with `--takeover`; only the supported removal opens the hosts, so a lapsed TTL cannot un-fence
production. A fence is declared with `lease --fence <host>... --for <workload> --reason "<why>"`
(`--holder` names who; without it the actor is `operator:<user>@<host>`): it appends the `fenced`
record, or updates the record with the same host set in place, so a repeated declaration cannot
grow the list. A removal is `lease --unfence <hosts> --holder <session> --reason "<why>"`: it
removes the fence record whose host set is exactly `<hosts>` and appends one `fence_log` entry
naming the actor, the time, the reason and the record it removed, so a fence that is gone still has
its history (`lease --list` prints it as `fence-log removed=…`). A workload whose first word is
`production` is the owner's live serve: its removal refuses without `--force`, naming what the
record protects. The log is append-only: a removal without `--reason` or `--holder`, or one naming
hosts no record covers, refuses and writes nothing.
**A manual edit of `.local/fleet-leases.json` still bypasses the path and leaves no entry** — the
ledger is a plain syncthing-shared file, so the record covers the supported path, not every
byte-level edit (the same direct-edit scope the window lock has). The legacy
`.local/fleet-window.lock` is still read, as a blanket hold for every declared host, because a
session that wrote one has not moved to a lease yet; the lease command refuses while one exists,
and the director never writes it. Only the canonical `.local/fleet-window.lock` and its legacy
`.scratch/` twin are read: a `fleet-window.sync-conflict-*.lock` copy (two existed on 2026-11-11) is
a syncthing artefact, and treating it as a declaration would block every lease — its own outage. A worker's beat renews the record, a report releases it, and an
expired record holds nothing, so a lost director stops holding the fleet after one TTL. Ledger
ranks match a declared host exactly (the `.30` tail is placement's shorthand, not the ledger's),
so a manual session leases the spelling `--hosts` uses.

**A declared window is hands off, and the repo's own launch paths refuse it.** Owner decision
2026-11-22. The campaign, `director lease` and `tools/queue-drip.py` already refused a declared
window; `tools/run-arm.sh` did not, so a direct arm could slip onto the fleet through the repo's
other launch path. It now reads `.local/fleet-window.lock` (and the legacy `.scratch/` twin) before
anything is launched and exits **19** with the file and its declared end named, reusing the
ledger's rules verbatim (`read_window`): a lock past its end still holds — a boot may be inside it —
and a lock with no parseable `window-end` holds as well, because an unreadable declaration is not
the absence of one. The window's own owner boots inside it with
`ARM_ALLOW_DECLARED_WINDOW=<reason>`, and the reason lands in `<receipt>/window-override.txt` so an
override is evidence rather than a silent bypass. **The direct-boot path is campaign-scope by owner
decision** (2026-11-22, ViBoard thread t21): the window lock and the lease ledger bind campaign
placement, and a direct manual boot is the owner's own act, not a path that has to consult them. A
human typing `sparkrun run` or `sparkrun benchmark` therefore bypasses the repo launchers by design,
and the rule stays enforced where the campaign places work — the launchers' exit-19 check above is
unchanged. The upstream request (sparkrun reads a declared-window file, accepts `--window`, or
exposes a pre-launch hook) is withdrawn unless the owner reopens it.

**Draining.** Manifest mode is unchanged: drained means exit 0 and stay down. A queue campaign
defaults to **polling** instead — every `QUEUE_POLL` (30 s) the serve loop re-reads the register,
**drained or not**, because the owner's requirement is "keep the available nodes busy" and the
register is where the next bootable row lands (an authoring row gains a `recipe`, another session
`unblock`s a row). Gating the poll on a drained plan was the 2026-11-21 defect: a pending arm the
free hosts cannot place yet (`plan.next_assignment` -> `None`, e.g. a quartet with two free hosts)
keeps `drained()` false indefinitely, so a row queued at 16:10 was still invisible to a plan built
at 00:12 and `NRestarts=0` hid it. Polling mid-run is safe by construction: `refresh` only adopts
rows for arms no lease has started (`Campaign.refresh` refuses a leased one) and only adds arms,
never a second assignment. The interval is what makes it a scheduler rather than a busy loop: rows
that are `blocked`, not bootable, or over the host count are excluded at read time and never
re-attempted, and the "no runnable rows" line is printed once per quiet spell — and only for a plan
that is actually drained, so a waiting arm is not reported as an empty queue. SIGTERM ends the run
through the ordinary service path. `--once` is the escape: run what is runnable now, then exit 0
like a manifest campaign — for a preflight, or an operator who wants one pass.

Preflight against the live register (no boot, no worker; it prints the exclusions, the skip lines
and the plan, and creates/updates `state.json`):

```bash
cd <checkout>/campaign
uv run --frozen python -m sparkrun_campaign.director serve --queue --dry-run \
  --hosts "$CAMPAIGN_HOSTS" --root "$CAMPAIGN_ROOT"
```

## Session/code director: the other half of queue mode

Owner directive 2026-11-22: *"there should be a campaign director for session or code work."* Queue
mode above dispatches **fleet** rows (`recipe` + `tp`). The register also carries rows a session can
do with no fleet at all — a doc sweep, a tool change, a measurement from existing receipts — and
those had no dispatcher, so they sat `queued` forever while a human read the board. **Implemented** as
`tools/session-director.py` (stdlib, no campaign import): its whole interface is
`tools/task-queue.py`, so a session-only dispatcher does not need the fleet campaign's package or its
`uv --project campaign` environment.

**Selection.** Read `task-queue.py queue --json` (the weighted, tiered ordering — the director never
re-derives it) and take rows that are: `state == "queued"`; no `recipe` and no `tp` (a fleet row is
the campaign's, never this director's); `blocked_by` empty or every blocker `done`; not an `ask`
row; and inside the dispatcher's declared scope (its `--lane` list and `--model` filter, if any).
Order is the register's, so a light row that unblocks a chain floats up exactly as it does for a
human.

**Assignment.** For each row taken: `update --id X --state scheduled --scheduled-by
session-director:<name> --window session:<name>`. That write is the hand-off: the row is no longer
`queued`, so a second dispatcher cannot take it, and `scheduled_by` names the only session that may
claim it. The dispatcher also appends one line to its own log (`.local/session-director/<name>.jsonl`:
`{row, worker, at, attempt}`) — the register is the queue, the log is the receipt of who was told.

**Worker.** A worker session polls for rows whose `scheduled_by` names it and claims one with
`update --id X --state running --claimed-by <session> --job-id <job>` **before** doing any work. That
claim is the same rule the fleet campaign follows: the state in the file is the claim, a message is
not, and the job id is the literal job the worker holds (the sparkrun task id for a boot, the
worker's own session/task handle for code work). The worker then reads the row's `notes`/`provenance`
as its brief and writes its result where the row says (a receipt path, a commit, a doc line).

**Return.** Three exits, and only the worker may take them: `done --id X --evidence <receipt>`; back
to `queued` with a note saying why the attempt failed (the dispatcher may then hand it out again);
or `blocked` with an edge to the row that is now the work — including an `ask` row when the worker
discovers an owner input it cannot supply. A worker that cannot finish **must not** leave the row
`running`: that is the stale claim the reconciliation pass reports.

**Expiry.** A `scheduled` row is an assignment, not a lock. The dispatcher returns any `scheduled`
row older than its `--assign-timeout` (default 30 min) to `queued` with
`--notes "<old> … session-director: assignment expired after N min"`, so a worker that died between
assignment and claim cannot park a row forever. `scheduled_at` is the only clock it needs.

**What it never does.** It does not boot anything, hold a fleet lease, touch a `running` row, open a
`blocked` row (that is the owner's or the blocker's), answer an `ask`, or edit a row's notes beyond
its own stamp line. It never writes `done` for work it did not do.

**Concurrency and failure.** The register's compare-and-swap already refuses a write built on a
stale read, so two dispatchers racing on one row means one loses loudly and re-reads. The director is
idempotent per tick: a row it already scheduled is skipped because it is no longer `queued`.

**Why this is safe.** The states are enforced by `check` (a `scheduled` row must name its
dispatcher; `blocked` must name a blocker; `ask` must be a root), so the dispatcher cannot invent a
state the register rejects.

### Running it

```sh
# one tick, nothing written: what it would hand out, and to whom
uv run python -B tools/session-director.py --once --dry-run

# the live single-row path: ONE row, assigned to a named worker, logged, then exit
uv run python -B tools/session-director.py --once --dispatcher-name worker-a --limit 1

# the loop a dispatcher service would run
uv run python -B tools/session-director.py --dispatcher-name worker-a --interval 60
```

`--limit` defaults to 1 on purpose: the live path hands out one row, so a dispatcher never
mass-assigns work nobody is waiting for. `--dispatcher-name` is required for a real run (an
anonymous assignment names no worker that may claim it); `--lane`/`--model` narrow the scope;
`--assign-timeout` is minutes. Exit codes: 0 ok, 1 the register or a write failed (the message names
the row), 2 usage. The JSONL log is `.local/session-director/<name>.jsonl`, one line per assignment:
`{"row", "worker", "at", "attempt"}`.

**The worker side, exactly.** A worker session polls for rows whose `scheduled_by` is
`session-director:<its name>`, and claims one before doing anything:

```sh
uv run python -B tools/task-queue.py queue --json | jq -r '.[] | select(.state=="scheduled" and .scheduled_by=="session-director:worker-a") | .id'
uv run python -B tools/task-queue.py update --id <row> --state running --claimed-by worker-a \
    --job-id <job>
```

Then it does the work and returns the row: `done --id <row> --evidence <receipt>`, or
`update --id <row> --state queued --notes "<old> — <why it failed>"`, or `blocked` with an edge to
the row that is now the work (an `ask` row when it needs an owner input). A worker that cannot
finish must not leave the row `running`; the expiry sweep only returns `scheduled` rows, so a stale
claim is the reconciliation pass's finding.

## Wire protocol

A Unix stream socket at `<campaign-root>/director.sock`, one JSON object per line, one request per
connection. Not HTTP, and not a port: the director spawns every worker on the same host, so a
filesystem path reaches all of them, while the head's TCP ports are contested (serves bind
8000/8010, a BeeGFS daemon holds 8010) and a collision looks exactly like a boot that never becomes
ready. A socket path also needs no authentication.

Worker → director:

```json
{"op": "poll",   "worker": "w1"}
{"op": "beat",   "lease": "<arm>@<attempt>"}
{"op": "report", "lease": "<arm>@<attempt>", "rc": 0, "note": "log .../arm@1.log"}
```

Director → worker:

```json
{"op": "assign",   "lease": {"id", "arm", "path", "hosts", "tp", "env", "expires_at"}}
{"op": "idle",     "retry_after": 5.0}
{"op": "ack",      "status": "measured"}
{"op": "revoked",  "reason": "lease expired or unknown"}
{"op": "error",    "reason": "..."}
{"op": "shutdown"}
```

**Cadence.** An idle slot polls every 5 s. A running arm beats every 20 s from a thread, because the
worker blocks on the executor for 20–130 minutes and a blocking worker cannot prove it is alive.
Polls are one local round trip; their cost is noise against an arm.

**Lease and reclaim.** The lease TTL is 300 s: fifteen missed beats. The bound that decides it is
the director's longest in-request stall, not a dead worker's detection latency — `_report` reaps
before it answers, and that reap is two listing probes, one `sparkrun stop` (bounded at 60 s),
per-container removals and the verifying re-probe, under 160 s worst case. A lease that expired
while another worker's report was being reaped would re-boot a live arm, which is the waste this
design exists to prevent; five minutes of detection latency is noise against a 20–130 minute arm.
A short axis is chosen the other way everywhere else in this tree (the watchdog counts observations,
not durations); here the asymmetry of the two mistakes decides it.

A lease past its deadline is expired by the director, and the arm comes back **pending but not
assignable** until its hosts are proven clean (`needs_reap`). The reclaim path is the same
`fleet.reap` that runs after every arm, on every host of the lease:

1. list containers carrying this recipe's `sparkrun.recipe` label, on **every** host of the lease;
2. `sparkrun stop <task>` for each task id recovered from a container name, then `docker rm -f` for
   survivors;
3. re-probe; report clean only if the second probe is empty.

A failed probe is never read as clean: `fleet.leftovers` raises, and the arm is blocked with the
host named. A blocked arm is not retried by the running director (hammering ssh is not evidence); a
restart retries, and a successful reap returns it to the queue.

The wire protocol is deliberately not where readiness lives. The director never probes an endpoint:
readiness, the dead-serve verdict and the serve-log capture belong to `run-arm.sh` and
`tools/boot-watchdog.py`, and the director's five-minute lease clock must never be able to kill a
loading boot.

## Persisted state and resume

One JSON document, `<campaign-root>/state.json`, rewritten on every transition: serialise, write
`state.json.tmp`, fsync it, `os.replace`, fsync the directory. A power cut therefore leaves the old
document or the new one, never a truncated one. A `flock` on `state.json.lock` makes a second
director refuse to start — two directors over one plan is the double-boot this project exists to
prevent, so the refusal is at open time.

Per arm: `path`, `tp`, `pp`, `nodes`, `env`, `memory_risky`, `exclude_hosts`, `allow_hosts`,
`window`, `status`, `attempts`, `failures`,
`lease`, `needs_reap`, `last`, and a bounded history of transitions. Statuses are `pending`,
`leased`, `measured`, `failed`, `skipped`, `blocked`. There is no separate `running`: the lease is
the record of what is running.

Start-up (`Director.prepare`) is the resume, in this order:

1. read the skip source; print every `skip:` line; refuse to start if a marker's citation no longer
   resolves (the verdict is untrustworthy, and planning without it is how a recorded negative gets
   booted);
2. read the receipts; print every arm it will not boot because the numbers already exist;
3. expire any lease the previous life left behind;
4. for every arm with a reap outstanding, reap its hosts and record the result;
5. re-check every unresolved arm against the receipts — an arm measured while no director was
   listening becomes `measured` with a receipt of its own and no boot;
6. only then bind the socket and spawn workers.

Assignment re-checks the receipts too, not only start-up: a reclaim can land between a worker's
last cell and its report, and the arm must not be handed out for numbers that are already on disk.

After a reboot the same path runs: `state.json` is on the head's disk, the leases are stale, and
step 3–4 cleans up the containers the reboot did not stop. Nothing about a campaign lives only in
the director's memory.

### State reconciliation: register, state, CLI

Three writers can disagree about one arm, so one precedence rule decides, newest decision first:

| Writer | Wins for | Why |
|---|---|---|
| `--retries` on the command line | every arm, at open | The operator restarting to retry a terminal arm is the newer decision; an omitted flag keeps the number the previous life stored instead of resetting it to `0`. |
| `--max-nodes` on the command line | the ceiling `state.json` stores, and so every arm's plan-build verdict | The approval is a policy, not a memory: an omitted flag keeps the stored ceiling, and a shape over it is `unplaceable` at plan build rather than a pending arm waiting for hosts that will never be free. |
| `--receipts-root` on the command line | `ARM_RECEIPTS_ROOT` in every arm that can still run | It is this run's decision and the evidence readers look under it; an executor writing elsewhere produces numbers the campaign cannot attribute. |
| The register row (queue mode) | `env`, and `path`/`tp`/`task` while no reap is outstanding, for an arm that is not leased, measured or skipped | The row is the current launch plan: a client hook or readiness timeout added since the last attempt must reach the next boot. `path` waits for the reap because the containers a reap must find are labelled with the path that launched them. |
| The state record | every field of an arm that is leased, measured or skipped | The record is what is running or what ran; rewriting it would make the state disagree with the receipt it produced. A new attempt is a new decision, so the row's `env` applies to it. |
| The register no longer carrying a state arm | block, never boot | A dropped row means another session or a human closed that work; the campaign's own state cannot see why. |
| A blocked arm | retried on a restart only (`prepare`), and only with `needs_reap == []` | A running director does not retry a blocked arm; a row flipped back to `queued` says the external gate opened, not that the hosts are clean. |
| The register row at assignment time | the lease itself | The plan is cached between reads, so the row is re-read before the claim and again before the lease: `queued`/own-claim plus an explicit empty `blocked_by` are required, a non-runnable sibling for the same recipe holds the arm, and a disagreement with `state.json` is logged with the stricter record winning. |

`prepare` proves that reap (step 4) before reconciling, and `Campaign.cleared` is the one transition
that drops `needs_reap`. A register `unblock` therefore reaches `pending` only through it: a queued
row alone can never turn an unverified host into an assignment, and the arm is named in the log
(`queue-blocked: <arm> (row runnable again, but hosts still need a verified reap: …)`), so a
status-only unblock is a stated refusal rather than a silent no-run. When the register no longer
carries an arm the campaign holds, reconciliation blocks it with the register's own reason
(`queue-blocked: <arm> (…)`).

An attempt is a lease issued, never a report: a boot killed before it reported is an `attempt` on
the receipt but not a `failure` in the retry budget, so restarting a killed arm is counted honestly
and `--retries` remains the only lever over re-boots.

That lever is still bounded by the register. `plan.next_assignment` reads only state.json, so
reconciliation blocks a `failed` arm whose row is not runnable as well as a `pending` one;
widening `--retries` therefore cannot reach past a hold, and the assignment re-read (§The claim is
the lock) is the second gate for a hold written after the last reconcile.

## What "measured" means

`evidence.done(arm_dir)` reads fields, never presence:

- `house.yaml`'s unindented `ladder` must be `ok`, or `failed (rc=N)` for a boot that finished and
  a ladder that did not;
- a `ladder.json` that parses must contain a cell (`benchmarks` / `cells` / `runs` non-empty);
- a `ladder.yaml` proves nothing — `run-arm.sh` writes it the moment a benchmark starts, so it is
  exactly the artefact an arm that died before its first cell leaves behind;
- `quality.json` is the executor's normalised client cell: `producer` names the
  `ARM_EXTRA_CLIENT` command, `client` maps each file the successful hook wrote to its parsed JSON.
  It must carry at least one non-empty cell or score object; a truncated or empty envelope is not a
  measurement, and the executor writes none at all for a failed hook or one that wrote no JSON, so
  the client's own output is the only source of its values;
- `accuracy_status` is carried into the receipt beside the score's log, not copied as a number.

The worker reports a return code; the director decides the status. `rc=0` with a partial ladder is
`failed`, and an `rc=4` with a full receipt is `measured`. The receipt records both, so the
disagreement is auditable (`status` beside `ladder`).

## Reused from `tools/` versus reimplemented

| Thing | Decision | Why |
|---|---|---|
| `tools/run-arm.sh` | **Reused as a subprocess**, extended with the client-cell normalisation | It is the measured executor: readiness loop that also polls the watchdog, serve-log harvest before teardown, all-rank removal by name, `rc=6` leftover gate, `rc=7` replayed-state gate. Its `ARM_EXTRA_CLIENT` block now also writes `quality.json` (the hook's own JSON plus a `producer`) for a successful hook, the fixed name the receipt predicate reads. |
| `tools/boot-watchdog.py` | **Reused as a subprocess**, spawned by `run-arm.sh` | Items 3 and 4 are its behavior (two observed absences, serve log captured before the stop). The director deliberately has no serve liveness logic. |
| `tools/next-arms.py` skip reader and receipt predicate | **Reimplemented** (`evidence.skips`, `evidence.done`) | Importing a dash-named script from another project is a hack, and its CLI is fleet-shaped (it ssh-probes nodes), so importing it would drag a probe into the decision path. The measured-artefact set (`quality.json` included) and its content checks are mirrored, and a parity test compares both implementations over the whole tracked tree and over shaped receipts — including a valid and a truncated client cell — so drift fails the suite rather than the campaign. |
| `tools/next-arms.py` manifest/placement | **Reimplemented** (`plan.py`) | Its placement copies node lists out of a live probe and prints launch lines; the campaign needs a queue and leases. Same manifest shape is accepted. |
| `tools/task-queue.py` register | **Shelled out to** (plan source and claim writer) | It owns the register: the ordering (`queue --json`, so the weight arithmetic has one implementation), and every write (claim, done, note) through its own atomic save. Editing the JSON here would race that save. A manifest campaign never touches it. |
| `sparkrun` CLI | **Shelled out to**, never imported | `AGENTS.md` keeps `plugins/` as the one tree that imports sparkrun. The executor already shells out, and a subprocess keeps the suite runnable with no sparkrun and no GPU. |

### The per-node daemon preflight (in `run-arm.sh` since d6fae84)

- **The probe is a new ssh-to-`sparkrun` dependency.** `run-arm.sh` has never run anything on a node
  but `bash -s` and `docker …`, so the remote binary and `HOME` are resolved, never assumed: one
  `bash -s` per host that prepends the PATH sparkrun's own remote detection uses
  (`$HOME/.local/bin:$HOME/.cargo/bin:/usr/local/bin:/usr/bin:/bin`,
  `orchestration/systemd_service.py:262-268`), prints `command -v sparkrun` and `$HOME`, then calls
  the resolved absolute path with `HOME` pinned to it. Measured 2026-11-08: `which sparkrun` →
  `/home/red/.local/bin/sparkrun` and `$HOME` → `/home/red` on every node, the same pair sparkrun's
  own detection returns, and the launch's one-liner form (`ssh <host> <command>`,
  `orchestration/ssh.py:705`) runs under the same sshd `HOME` — the probe follows the launch's
  environment instead of guessing one.
- **Why it is pinned.** A wrong `HOME` reports a running daemon as down: measured on the head,
  `HOME=/tmp/wrong-home … daemon status` answered `"running": false` where `HOME=/home/red`
  answered `true`. The preflight must not be able to refuse the fleet on its own environment.
- **Not `daemon resources list`.** It is not a liveness probe and has no RPC behind it: it reads
  *this controller's* reservation table (`cli/_daemon.py:409-413` → `reservations(config_path.parent)`,
  `core/coordination.py:311-316`), so it can never see another host's daemon.
- **Exit codes do not discriminate.** `daemon status` exits 0 for `"running": false` and for `true`
  alike (measured 2026-11-08), so the field decides, never `$?`.
- **Three outcomes, not two** (the `boot-watchdog` `no_probe` idiom): `"running": false` is the
  inactive-daemon refusal, exit **9**, naming the host and `sparkrun daemon start`; a probe that
  could not read — ssh non-zero, binary not found, output without a `running` field — is
  **unverifiable**, exit **10**, naming the probe and what it could not read; `"running": true`
  proceeds. A failed probe must never render as "daemon not running", and an unreachable host is
  unverifiable: it neither continues the arm nor concludes the daemon is down.
- **Evidence.** One `daemon-preflight.txt` in the arm's receipt directory, a line per host —
  `<host>,<resolved binary>,<HOME>,<the status line or the probe's stderr>` — written before any
  refusal, so a refused arm says which environment it probed. A refusal with no recorded probe is
  unfalsifiable.
- **Placement.** After the arm's last precondition (the slot gate) and before the exit-capture arm
  loop, therefore before the launch. Arming first is a leak: the EXIT trap that kills the watchers
  is installed further down, so a refused arm would leave one `docker events` client per host.
- **Taken exit codes.** `exit 1` usage / no container / no chdir, `rc=2` ladder, `rc=3` instrument,
  `rc=4` readiness ceiling, `rc=5` and `exit 5` missing artefact and failed launch, `rc=6` leftover
  survivor, `rc=7` and `exit 7` replayed state, `exit 8` slot-limited; 9 (inactive) and 10
  (unverifiable) the daemon verdicts; `exit 11` pool-unhealthy or unresolved model path, `exit 12`
  model snapshot missing, `exit 13` pool reconnecting, `exit 14` not a launch host, `exit 15`
  window guard not armed.
- **Tests** (`tests/test_run_arm_tool.py`, a fake `ssh` on `PATH` returning each case): one host
  inactive → exit 9, that host named, nothing launched; all active → the next step runs; ssh
  non-zero, or a status with no `running` field → exit 10 with no "not running" claim; negative
  control — with the block removed the inactive host's arm launches and the exit-9 assertions fail.

## Failure modes a campaign run has shown, and what prevents each

| Observed | Structural prevention |
|---|---|
| The driver had an inline `derive()` and never read the skip source, so two recorded negatives were booted | The skip source is read in `prepare()` before the socket exists or a worker is spawned; a stale citation stops the start. New code cannot reach an assignment path without passing it. |
| Completion was presence-only (`is_file()` + size > 0) and could not tell a partial ladder from a measured one | `evidence.done` reads fields and the cell table; the worker's rc cannot promote an arm. Two negative controls keep the old predicates in the suite as failing examples. |
| A watchdog-reaped TP=2 arm left rank 1 running on the second node | Reap enumerates by the recipe's own label on **every** host of the lease and re-probes; the listing is never rank-filtered, and a survivor blocks the arm instead of passing as clean. Control: the rank-0-only check. |
| 2.02 node-hours lost because one stream's last arm ran 132 minutes while the other node was idle | Assignment is dynamic from one queue (`plan.next_assignment`); nothing cuts the plan into per-node slices. Control: the static slice leaves a free node with nothing runnable while work is pending. |
| An inactive per-node `sparkrun` daemon surfaced as `[3/6] Distributing resources` then `[Errno 70] Communication error on send: /home/red/.cache/huggingface/token`, a token/permission error that it is not (leases `@3`–`@6`, 2026-11-08) | `sparkrun daemon status` on **each** host of the lease before the launch, and `sparkrun daemon start` on any host that answers `"running": false`. |
| A worker (or the host) dies mid-arm, and the arm's containers keep running | Leases expire; the arm becomes pending-with-a-reap; the reap runs on all its hosts before it is handed out again. The worker also stops its own slot after 12 unreachable polls, so an orphan cannot outlive a crashed director indefinitely. |
| The campaign leased two memory-heavy TP4 quartets onto `.30`–`.33` (2026-11-10), and on the same day attempted a quartet on ranks another session had declared in `.local/fleet-window.lock` | Every multi-rank boot writes a fleet lease first and refuses when any rank is leased; another holder's lease (or a declared window) removes those ranks before placement, and a memory-risky shape that needs an excluded host is refused unless its own declaration names it, its window is named, and its guardrails are proven. |
| A six-node TP=2 x PP=3 shape could not be expressed at all, so the full-fleet claim was a human window with no lease | A manifest arm's rank count is `tp * pp`; the lease names all six hosts and refuses when any one is held. |

## Dependencies

**None.** `pyproject.toml` declares an empty dependency list on purpose: the whole design is
`socket` + `socketserver` (protocol), `json`/`os`/`fcntl` (state), `subprocess` (fleet + executor),
`argparse`, `threading` (worker heartbeat) and `unittest` (tests). `uv` manages the interpreter and
the project directory; `[tool.uv] package = false` means nothing is built or installed, so a start
needs no network and no build backend. `pytest` was not taken: the repo's convention is stdlib
`unittest`, its guards are judged by negative controls rather than by framework features, and one
test command for both trees is worth more than richer assertions.

The cost of `package = false` is that the package is imported by path, not installed: commands that
use `-m` must run with the campaign directory as the working directory (the systemd unit sets
`WorkingDirectory`), and the test command passes `-t campaign` so discovery puts
`sparkrun_campaign/` on `sys.path`. That is the trade for an offline-capable start with no build
step.

## Tests, one command, and CI

The one command, from the repository root:

```
uv run --project campaign --frozen python -B -m unittest discover -s campaign/tests -t campaign
```

`--frozen` keeps a run on the committed `uv.lock`; drop it only when changing `pyproject.toml`.
A single module or case, from `campaign/`:
`uv run --project . --frozen python -B -m unittest tests.test_director`, or
`... tests.test_director.Resume.test_a_report_for_a_reclaimed_lease_is_ignored`.

CI runs **exactly that command**, as the step `Campaign driver suite (its own uv project, zero
dependencies)` in `.github/workflows/gate.yml`. It runs on the hosted runner because nothing in it
needs a GPU, a node, docker, ssh or sparkrun: the director is driven through a fake fleet with
fixture receipts. The subprocesses it starts are `git` (the parity fixture and the register
round-trip) and, in one register test, `tools/task-queue.py` itself — a stdlib script, so the hosted
runner already has everything it needs.

One smaller gate change came with it: a `py_compile over the campaign tree` step, because the
documented loop compiles `tools`, `plugins` and mod Python only, and `tests/test_ci_workflows.py`
pins that loop verbatim — so the campaign tree gets its own step rather than an edit to the
documented command. Before this phase the tree was invisible to the gate: not compiled, not tested.

Checklist to test map:

| Item | Where | State |
|---|---|---|
| 1. reads the skip source, prints `skip: <arm> (<verdict>, <doc>:<line>)` before any boot | `test_evidence.SkipSource`, `test_director.SkipSource.test_skip_lines_are_printed_before_anything_can_be_assigned`; journal + 5 `skipped` receipts, 2026-11-07 | **green** |
| 2. reads receipt FIELDS, not file presence | `test_evidence.ReceiptFields`, `test_director.CompletionIsReadFromReceipts` | **green** |
| 3. reaps a dead serve in ≤ 2 probes | `test_checklist_hardware` (skipped) + `tools/boot-watchdog.py`; `verdict=dead` at t=43 s (labquant) and t=95 s (cyankiwi), 2026-11-07 | **green** |
| 4. preserves the serve log across that reap | cyankiwi's 26 KB `serve-reaped-*.log`; labquant's log was absent in the container and its live `docker-*.log` was retained instead, 2026-11-07 | **green** |
| 5. reaps every rank | grammar and listing (`test_fleet.Leftovers`); TP=2 labquant's rank-1 container removed on the second host, 2026-11-07 | **green** |
| 6. no container behind on any host | block-and-record (`test_director.Leftovers`); post-campaign probe 0 containers / 0 volumes on both hosts, 2026-11-07 | **green** |
| 7. resumes a half-finished campaign after a reboot | `test_state.Leases`, `test_director.Resume`; service stopped/started at the first receipt, same plan resumed and no terminal arm re-booted, 2026-11-07 | **green** |
| 8. writes per-arm receipts | `test_director`; 7 receipts (5 skipped, 2 failed) in the 2026-11-07 campaign | **green** |

Every off-hardware item carries a negative control: presence-only completion accepts a partial
ladder, a manifest-only plan boots a recorded negative, a static slice strands a node, a resume that
trusts the state file re-boots a live arm, and a rank-0-only leftover check reports clean with rank
1 alive. The four hardware items still have their skipped harness tests in
`test_checklist_hardware.py`; the 2026-11-07 run is the evidence that closed them.

`campaign/tests/test_leases.py` pins the 2026-11-11 rulings: a multi-rank boot writes its fleet
lease before assignment and another holder's lease (or declared window) is honoured, `.30` is
waivable only with a named window plus the guardrail proof and otherwise refuses naming the host
and check, and TP=2 × PP=3 leases six named ranks and refuses when one is held. The guardrail
fixtures are the 2026-11-11 earlyoom capture (including the `--dryrun` lines) and the stale-guard
control: a process scan is gone, so the eleven dead-window guards cannot pass anything and only an
executable script under the declared window does; `plan` is pinned to print a six-rank placement
with the head last, refuse a missing guard script, place a quartet without touching the head, and
write no state or ledger. The record-host gate is pinned there too (`RecordRoot`, and the
`PlanOnly` cases): a six-rank shape refused when it cannot avoid a declared record host, the same
refusal for a record host this process does not sit on, the declared `--accept-record-risk` text
reaching both the journal and `state.json`, and a quartet that fits outside the record host placing
normally while one that only fits by taking it waits.

Counting the root suite from a committed tree needs **the repository's own interpreter**: archive the
tree, then count it with that clone's `.venv/bin/python -B -c
'import unittest;print(unittest.defaultTestLoader.discover("tests").countTestCases())'`. A bare
`uv run` in the extracted tree builds a fresh venv and reads 1368 against the same tree's 1410,
because `tests/test_qwen3_vl_embeddings.py:26` imports `jinja2` and discovery turns that into one
failed module. The totals themselves stay in `AGENTS.md`, which owns them.

## Per-arm receipts

`<campaign-root>/receipts/<arm>.json`, written atomically at the end of every arm — measured,
failed, blocked, or found measured on disk at start-up. Fields: campaign, arm, recipe path, tp,
hosts, lease id, attempt, start/end, `rc`, `status`, `reason`, `measurement_dir`, `measured`,
`artefacts`, `serve_logs`, `ladder`, `accuracy_status`, `marker_shape`, `house_score`, `client`,
`metrics_status`, `oom_watchdog`, `watchdog`, `leftovers`. `marker_shape` names the `house.yaml` shape the
outcome fields came from: `run-arm`'s flat marker (`suite`/`ladder`/`accuracy_status`) or
sparkrun's nested
`sparkrun_benchmark` sidecar, whose outcome lives under `benchmark`/`results` and which carries
no ladder field of its own. `house_score` carries the sidecar's own `results.json.final_score`,
because a fabricated `ladder: ok` would let a sidecar recording a failed run read as measured.
`ladder` is never left blank: a flat marker's own verdict is copied verbatim, and for any other
shape the field names the artefact the cells came from and its row count
(`measured — ladder.json (7 rows)`), says `absent — no ladder artefact in this receipt`, or names
the defect (`not a measurement — ladder.json parses to no cell`). The 753B second boot measured
seven rows into `ladder.json` while its receipt read `ladder: ""`, so the cells had to be
recovered from the CSV; the field is a receipt account, not the verdict — `done()` still decides
measurability, and a sidecar's house score can measure an arm whose ladder is absent without the
ladder reading as `ok`. `metrics_status` is read from the scrape's own artifacts —
`metrics-status.txt`'s per-host `<status> host=… url=… reason=…` lines and the
`metrics-<host>.txt` bodies — and never through the marker, because a `sparkrun_benchmark`
sidecar discards every flat key. `captured` needs that host's own non-empty body or the field
says `disagrees — …`; a missing artifact is `{"status": "", "reason": "no artifact"}`, so a
scrape that never ran is never `absent` (the engine exposing nothing). `oom_watchdog` is the who-killed-the-serve verdict, read from `oom-watchdog.txt` beside the marker: `earlyoom-terminated` (a journal line names the process; earlyoom sends SIGTERM, so the engine exits 143), `cgroup-oom` (a container `--memory` limit killed it — the docker `oom` event the exit capture records, with no result artifact; the serve dies under PID 1 `sleep infinity`, so the container exits 0 and no exit code exists), `clean` (a readable journal, an exit outside {137,143}, a result artifact) or `unknown` (a 137/143 with no line, an unreadable journal, no artifact — never a default to `clean`), with the quoting line, the exit/unread/artifact facts and `cgroup_oom` in `reason`. `client` is the
arm-scoped extra client's receipt (`client/client.json`: cell, image_id, rc), empty when the arm
ran no extra client. The numbers themselves stay where the executor wrote them
(`~/benchmarks/tp12-<date>/<arm>/`); the receipt is the campaign's own account of the arm and
points at them, so a reader never has to guess which window a status refers to.

## Supervision on the head

A **per-user** unit: the campaign runs as the account that owns the checkout and the SSH keys, and
no step needs privilege. `loginctl enable-linger` is what makes it survive the last SSH session
ending, and a reboot.

**A node chosen to drive needs the cluster profile there first.** `tools/run-arm.sh` launches with
`--cluster WOPR` and refuses as a launch host (exit 14, before any container) on a machine without
`~/.config/sparkrun/clusters/WOPR.yaml`: sparkrun's only fallback is an anonymous cluster, which
fans the weights out per node and measures a different arm, so the refusal is the honest answer.
Driving from a host that is not a rank therefore means copying the profile there first
(untracked, `umask 077`, carrying the shared cache and `skip_fan_out`), then installing the unit.
The record root on that host must stay outside the rank set (§A rank that holds the campaign
record is a second, different risk); when the only available driver is a rank, the plan refuses
until `--accept-record-risk "<why>"` declares it.

Install (no root anywhere):

```bash
# 1. one time: user services run without a login session (also after a reboot)
loginctl enable-linger "$USER"
loginctl show-user "$USER" -p Linger                  # expect: Linger=yes
# If the distribution's policy forbids self-linger, `sudo loginctl enable-linger <user>` is the
# only privileged step: a one-time permission, not a root daemon.

# 2. the per-head run definition. Untracked on purpose -- it carries the node set, and a tracked
#    file with cluster addresses fails `tests/test_tracked_address_hygiene.py`.
umask 077
$EDITOR ~/.config/sparkrun-campaign.env
#   CAMPAIGN_HOSTS=<node-a>,<node-b>       # the pool; queue mode refuses .30/.35 by name
#   CAMPAIGN_ROOT=<home>/benchmarks/campaign-queue
#   CAMPAIGN_MANIFEST=<checkout>/.scratch/<campaign>/manifest.json   # only a manifest drop-in

# 3. install and start
mkdir -p ~/.config/systemd/user
cp <checkout>/campaign/systemd/sparkrun-campaign.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sparkrun-campaign.service
```

The shipped unit starts a **queue** campaign: the register is the plan of record, so
`mad-science/queue.json` under the checkout is read on every poll and the supervisor keeps
scheduling after the session that queued the work is gone. `CAMPAIGN_HOSTS` is the whole pool it may
rank; queue mode refuses at start-up if that pool names `.30` or `.35` (the head and the owner's
reserved tail), and the per-boot gates above refuse a busy, fenced or window-held host with a named
skip line.

A **manifest** campaign is a session's own run, not the standing service, so it is a drop-in that
names its manifest and keeps the same hosts/root:

```bash
systemctl --user edit sparkrun-campaign.service   # drop-in:
#   [Service]
#   ExecStart=
#   ExecStart=/usr/bin/env uv run --project %h/src/sparkrun-recipe-registry/campaign --frozen \
#     python -B -m sparkrun_campaign.director serve --manifest ${CAMPAIGN_MANIFEST} \
#     --hosts ${CAMPAIGN_HOSTS} --root ${CAMPAIGN_ROOT}
systemctl --user daemon-reload
systemctl --user restart sparkrun-campaign.service
```

`--queue` with no path is `mad-science/queue.json` under `--repo-root` (the checkout the package
lives in), so a checkout's own register is what the service reads. The same campaign can be started
by hand, which is what the operator command below does.

Preflight without booting anything (this is the human check for item 1 — it prints the `skip:` lines
and the plan, then exits; it does not bind the socket or spawn a worker, but it does create/update
`state.json`, which is the record of what the plan is):

```bash
cd <checkout>/campaign
uv run --frozen python -m sparkrun_campaign.director serve --queue --dry-run \
  --hosts "$CAMPAIGN_HOSTS" --root "$CAMPAIGN_ROOT"
```

It prints the register's skip lines, every hold by name, what `docker ps` saw on each host, and the
plan; exit 0 means the read itself was clean. Nothing is booted, no lease is written. The live
service owns the root's lock, so run this before enabling the unit, or against a separate `--root`;
while the service runs, its journal carries the same report.

Plan-only for a **manifest** (the `plan` command does not read the register): it writes nothing at
all — no `state.json`, no lease, no ledger — so it is safe while another session runs, and it prints
the same placement decisions a manifest `serve` would take:

```bash
cd <checkout>/campaign
uv run --frozen python -m sparkrun_campaign.director plan --manifest "$CAMPAIGN_MANIFEST" \
  --hosts "$CAMPAIGN_HOSTS" --exclude-host .30
```

It prints the chosen arm, the host order (excluded hosts last), and the proof lines for a waived
rank; exit 3 means placement or that proof refused, which is what `serve` would refuse (the arm is
blocked, never placed elsewhere).

Verification:

```bash
systemctl --user is-active sparkrun-campaign.service      # active
systemctl --user show sparkrun-campaign.service -p ExecStart -p WorkingDirectory
journalctl --user -u sparkrun-campaign.service -n 40 --no-pager   # skip lines, then holds
ls "$CAMPAIGN_ROOT"/state.json "$CAMPAIGN_ROOT"/director.sock
```

That the unit is not tied to a login session is shown, not assumed, by disconnecting and asking
again from a new shell:

```bash
systemctl --user is-active sparkrun-campaign.service      # still active
ps -o lstart= -p "$(systemctl --user show -p MainPID --value sparkrun-campaign.service)"
```

Stopping: `systemctl --user stop sparkrun-campaign.service`. SIGTERM goes to the director, which
signals each worker's process group; `run-arm.sh`'s own trap stops the serve, and whatever it could
not finish is reaped on the next start. Every start is a reconcile, not a replay: it adopts an
explicit `--retries`, writes `--receipts-root` into the arms it can still run, refreshes unstarted
arms from their register rows, and re-opens a blocked arm only when its row is runnable again and
its hosts are proven clean (§State reconciliation). `KillMode=mixed` plus `TimeoutStopSec=180` give
the director's 100 s worker grace and then that trap time to run `sparkrun stop`.
`Restart=on-failure` retries a crash (safe: every start resumes) and also retries a refusal — a
stale citation, a bad host set, a missing executor — because a supervisor that stays down on a
transient register read is the idle-node bug the unit exists to prevent; the journal carries the
reason until a human fixes it, and `StartLimitIntervalSec=0` keeps the retry from giving up. A
clean SIGTERM stop is not restarted. A drained manifest campaign exits 0 and stays down, which is
its completion signal; a queue campaign in poll mode keeps serving (§Queue mode) and is stopped
like any other service.

While a run owns the state lock, an operator reads it through the same module without disturbing it:

```bash
cd <checkout>/campaign
uv run --frozen python -m sparkrun_campaign.director status --root "$CAMPAIGN_ROOT"
```

A manual session's multi-rank claim is the same ledger the director writes (§Queue mode), so it
needs neither the campaign nor the legacy lock:

```bash
cd <checkout>/campaign
uv run --frozen python -m sparkrun_campaign.director lease --list
uv run --frozen python -m sparkrun_campaign.director lease --hosts "$NODES" \
  --holder <session> --ttl 14400 --window <window-name>
uv run --frozen python -m sparkrun_campaign.director lease --release <id>
uv run --frozen python -m sparkrun_campaign.director lease --unfence "$HOSTS" \
  --holder <session> --reason "<why>"      # the removal is recorded in `fence_log`
```

`.local/` is syncthing-shared, so a claim written on another checkout reaches the head on sync
delay; claims and boots belong on the head, which is where every session reads them. The ledger is
read by `tools/queue-drip.py` beside campaign `state.json` and the legacy lock, so a manual lease is
seen by the drip without a lock; a `fenced` record in the same document holds a production serve's
ranks permanently, and both the drip and every placement/proof path refuse them by name. A fence is
removed only through `lease --unfence`, which records who, when and why in `fence_log`; the live
`fenced` list then no longer holds the ranks, but the removal stays in the ledger's history.

Deliberately not done: a system-wide unit (needs root for no benefit), a timer (a campaign is
started by a decision, not a schedule), and `Restart=always` (a finished campaign must not restart
and re-read a plan whose arms are all answered).

## Running it

`campaign/bin/campaign` is the human wrapper: it resolves its own checkout, so it runs from
anywhere and nobody types the `uv run` line.

```bash
campaign/bin/campaign status    # per-arm state of the live campaign (the default)
campaign/bin/campaign leases    # every live fleet lease
campaign/bin/campaign plan --manifest <file>   # placement and head proof; extras pass through
campaign/bin/campaign log       # follow the service journal (journalctl, no uv)
```

Two overrides, each resolved exported → `~/.config/sparkrun-campaign.env` → the live unit's
`ExecStart`: `CAMPAIGN_ROOT` (else the unit's `--root`, else `~/benchmarks/h2h-20261107`, the
documented default, announced on stderr) and `CAMPAIGN_HOSTS` (else the unit's `--hosts`; with none
of the three it exits 2 naming the env file and the unit). The director runs from the caller's cwd
with the project on `PYTHONPATH`, so a relative `--manifest ./m.json` resolves where you stood.
`-v` first echoes the exact command. A missing `<root>/state.json` exits 2 naming the path and the
override: the live root is on the head.

## Phase 2: what the campaign run must show

One unattended campaign over the declared node set, covering the whole checklist in one run:

- the journal's first `skip:` lines precede the first `assign:` line, and no arm in the skip source
  is ever assigned;
- every `<campaign-root>/receipts/<arm>.json` exists, with `leftovers: []`, and none of the four
  hardware items is claimed without its evidence: `watchdog: dead` on the second observation, the
  harvested `serve-node_*.log` named in `serve_logs`, a TP=2 arm whose end-of-arm probe asked both
  hosts, and a post-campaign probe of the campaign's hosts with no `sparkrun_*` container;
- a deliberately interrupted restart (reboot or `systemctl --user restart`) resumes the same plan
  without re-booting a measured arm;
- the campaign ends drained, with the node-hour accounting the old driver lost: no node idle while
  a pending arm existed.

## Acceptance campaign (2026-11-07)

Phase 2's run, executed as one unattended service campaign over the declared pair. The manifest has
seven arms; five are answered by the skip source and must never be assigned, and two are boots:

| Arm | TP | Expected |
|---|---|---|
| `zz-labq-no-diag` | 2 | boot; dies before the engine writes `/tmp/sparkrun_serve.log`, so its `docker-*.log` is the only cause |
| `zz-cyankiwi-ornith-1.5-122b-awq-int4-dflash2-sglang` | 1 | boot; the retry the live capture exists for |
| `zz-spark-x2.6-4b-int8-sglang` | 1 | skipped, `recipes/explore/README.md` |
| `nex-n2.5-mini-uncensored-nvfp4-sglang` | 1 | skipped, `attic/cybersec/AGENTS.md` |
| `nex-n2.5-mini-uncensored-nvfp4-vllm` | 1 | skipped, `attic/cybersec/AGENTS.md` |
| `qwen3.8-flash-next-uncensored-nvfp4-sglang` | 2 | skipped, `recipes/cybersec/README.md` |
| `qwen3.8-flash-next-uncensored-nvfp4-vllm` | 2 | skipped, `recipes/cybersec/README.md` |

Restart point: the service is stopped and started again as soon as the first boot's receipt exists,
so the resume path is exercised while the second arm is pending. The proof is that the measured arm
is never booted again, the lease grace after the restart costs at most one re-boot of the in-flight
arm (`attempt: 2` in the cyankiwi receipt, re-assigned at 01:05:45 after the
`reaped … lease expired; 0 container(s) found` line), the same plan is reported, and no lease is
handed out before its hosts are cleared.

Each checklist item's evidence: the five `skip:` lines before the first `assign:` and five
`skipped` receipts (items 1 and 8); a `watchdog: dead` receipt with its harvested `serve-node_*.log`
(items 3 and 4); the `docker-*.log` from the live follower (phase 2's added capture); a TP=2 receipt
naming both hosts and an end-of-arm probe that asked both (items 5 and 6); the restart's journal and
the absence of a second assignment for the measured arm (item 7); and a post-campaign probe of both
declared hosts with no `sparkrun_*` container.

**Outcome (2026-11-07).** The campaign drained with 5 skipped and 2 failed, exit 0. Both boots died:
`zz-labq-no-diag` exited before the engine wrote its log (`watchdog: dead` at t=43 s; its live
`docker-*.log` holds only the entrypoint banner), and `zz-cyankiwi…` reproduced the fused-MoE
`384 vs 32` weight-loader failure with the watchdog preserving a 26 KB serve log (`verdict=dead` at
t=95 s). The restart point fired at the first receipt: the service stopped and started, the new
director honoured the outstanding lease for its remaining TTL, then reaped it (0 containers) and
re-booted that one arm once; the failed labquant arm was not touched. Post-run probes: 0 containers
and 0 volumes on both campaign hosts. Receipts: 5 skipped, 2 failed.

## Non-goals of phase 1

No boots, no docker, no ssh, no `sparkrun` invocation — the package has no code path that runs on
import. No host discovery: the node set is declared, because a campaign that picks its own nodes
would collide with any other session's window. (Amended 2026-11-07 by an owner requirement, which
overrules the original assumption that the register is "not used": what a campaign *discovers* is
work, from the register, and the declared-host rule is unchanged — the director still never chooses
a node. §Queue mode is the new rule; the manifest stays a valid plan source.) No automatic retry of
a *measured-and-failed* arm (`--retries 0` by default): a failure is recorded and reported, and
re-booting a recorded negative is the defect this whole tree exists to stop. No arm-duration cap: the executor and the watchdog
already bound the failure modes they can see, and a wall clock that kills a slow-but-loading arm
would cost the measurement.