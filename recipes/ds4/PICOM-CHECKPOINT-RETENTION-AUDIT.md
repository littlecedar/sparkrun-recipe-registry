# Picom checkpoint retention: does any of the 13 patches have a user here?

This note audits the 13 open and closed PRs in the `#21–#34` row of the
[Picom upstream census](README.md#upstream-census-picom-upstream) (`README.md:2774-2788`) against
`mods/aneda-launcher/launch.sh` and its README. The census table is the scope; `.scratch/queue.json`
and the retired `mad-science/queue.json` (archived in `autofactory-temporal/docs/legacy/mad-science-queue/queue.json`) are frozen snapshots and are not sources. PR #27 is skipped:
it belongs to the memory-growth family. The heads below were read on 2026-12-06 and are recorded
here, so a later state or head change reopens the row; the upstream file citations are against tag
v2.0 (`22a39ac2`), and the PR bases are mixed: #33's only commit `65c35ec9` parents the pin
`22a39ac2`, while #30's `cdd195cb` and the #28/#31 root `9428ae5` parent `7c123ad4`; the remaining
rows' bases are not recorded here. This is a read: no build, boot, image pull, or code copy was
made, and this note changes no recipe or launcher behavior.

## What the launcher already decides

- **Sparkrun owns restarts.** `launch.sh:27-28` drops upstream `service.sh`'s ring lock, restart
  supervision, and kept sessions. A serve exit stops every process (`:469-474`), so a restart is a
  whole-container restart, not an in-place engine restart.
- **The engine keeps and takes back nothing at a stop.** Rank 0 and ranks 1–3 start with
  `--disk-dir ${ROOT}/spill --disk-tag arm --keep-gib 0` (`:316-319`, `:351-353`). `--keep-gib 0`
  means nothing is kept and nothing is taken back (`docs/engine.md:1214`). This is a *stop-time*
  flag: it does not deny the live spill tier.
- **The live spill tier is 32 GiB.** `--disk-gib` is unset, so the engine default 32 GiB applies
  (`docs/engine.md:56,505`). The session store is likewise the engine default 12 GiB; the launcher
  passes neither flag, and the recipe's `ANEDA_ENGINE_ARGS` does not add them
  (`deepseek-v4.1-flash-1017-aneda-tp4-1m.yaml:123-139`).
- **The launcher carries no retention opt-in.** The engine argv at `launch.sh:309` (the recipe can
  extend it) sets no `DSGB10_ORDINARY_TEXT_*` or `DSGB10_ORDINARY_IMAGE_*` variable, and the
  front-end argv at `:451-466` sets no `--experimental-tail-cache-render`.
- **The stop path is thin.** Rank 0 removes only the stale engine and admin sockets (`:363-365`),
  passes `--table-file ${ROOT}/run/front.table` (`:457`), and holds a request for `--hold-s 600`
  (`:447-458`) while the engine is down.

## `front.table`: the file survives, the state does not

The comment at `launch.sh:363` means the table is not unlinked; it does not mean a table is
written. dsfront loads it at `frontend/src/main.rs:155` and saves it only on its own SIGTERM path:
the handler at `:177-186` closes the gate (`:184`, which answers gate waiters immediately), the
process then waits for every listener to drain (`:195-197`), and only then calls `save_sessions`
(`:201`). The save writes a file even with zero sessions (`frontend/src/session.rs:144-183`), and
the load deletes the file after reading it (`session.rs:196`), so the table is one-shot.

That makes the outcome conditional on the stop shape. A request waiting on `--hold-s` does not delay
the save, because `gate.close()` releases it. An in-flight generation or a request held on the
engine keeps the graceful shutdown waiting with no drain deadline; if the container's stop grace
expires first, the save never runs. An idle SIGTERM writes the table in milliseconds; a stop with a
held request may outlive the grace period. Whether the aneda container's grace period is long enough
in that shape is the stop-path boot cell below, not a proven code defect.

The lane's receipt does not settle it. `README.md:2307-2310` quotes `session table: none saved at
…` (`picom-ladder-20261117/launch.log:64`), and those held boots were watchdog-killed at exit 137
(`mad-science/SESSION-RECORD.md:13497-13501`). That receipt is from the **picom** arm. A killed boot
cannot reach the save, so `none saved` proves no save ran, not that the table was empty, and no
aneda stop log is in the repo to show either shape. Even when written, the table carries session
text and token ids (`docs/engine.md:1186`), not KV state. With `--keep-gib 0` the engine takes no
session back after a restart (`docs/engine.md:898,1214`), so the table's ids have no engine state to
resume. The premise is true of the file and false of any usable checkpoint across a sparkrun
restart.

## The 13 rows

| PR, state, head, files ± | Retention behavior and implementing hunk/path | Default and dependency | Launcher contract and disposition |
|:--|:--|:--|:--|
| **#21** Preserve usable text checkpoints under memory pressure · open · `e0aac69243fcd43622f5c63b8e87de74dd92a121` · 12 files +672/−28 | Spilled **text** restore prefers one reachable window: `engine/model/state.cu` `Model::Impl::state_unspill(h, window_limit, preferred_snap, window_first)` and `engine/server/serve.cpp` `unspill(h, prompt, text)`; `engine/server/main.cpp` adds `--keep-early-snapshot` and `--min-session-mib`. | Window priority always-on; both flags opt-in; no dependency. | `--keep-gib 0` (`launch.sh:318,352`) is stop-time and does not deny this intra-serve spill; the 32 GiB disk tier is live (`docs/engine.md:56`); the launcher sets neither flag (`:309`). **needs a boot** — cell is `cached_tokens` and TTFT on a long text history before and after eviction. Reading cannot say whether this arm's 12 GiB store evicts a history a client returns to, or what the reuse is worth. |
| **#22** Reuse matching image prefixes with bounded in-memory retention · closed · `9428ae5196b751a61c14e40f15661a1106644aa8` · 13 files +505/−29 | In-memory **image** prefix cache for completed RAM-only sessions on one connection: `engine/server/serve.cpp` `prune_images()` and `ordinary_image_cache_enabled()`, `engine/server/image_prefix.h`, `frontend/src/server.rs`. | Opt-in `DSGB10_ORDINARY_IMAGE_PREFIX_CACHE=1`; closed-not-merged, and its commit is #28 commit 1. | No image env at `launch.sh:309`; any user belongs to #28. **no user** in this family — an image-prefix cache cannot serve a text-retention state; closed-not-merged and subsumed by #28. |
| **#23** Document an opt-in 2 GiB checkpoint pool for long text histories · open · `352b578d5ac82edbf0f68d15abaef6486f570c5a` · 1 file +17/−0 | Docs only: `README.md` documents `--session-gib 2` and, with #21, `--min-session-mib 2048`. | Opt-in docs; depends #21. | The launcher leaves `--session-gib` at 12 GiB (`launch.sh:316-319`, `docs/engine.md:56`) and gates on 100 GiB MemAvailable (`launch.sh:116,300-301`), not the documented 2 GiB pool. **no user** — a documentation hunk has no runnable state on any arm; the impossible condition is a docs diff changing engine behavior. |
| **#24** Choose the furthest usable checkpoint for image follow-ups · closed · `88cf71ed79e356d41d0240ae59ae132454c0afa4` · 15 files +796/−40 | Selects the furthest feasible **image** history after a restart: `engine/server/serve.cpp` (`image` sessions never enter the spill/keep files; `image_owner`, `image_spans`), tests `engine/server/tests/test_image_restart.{cpp,py}`. | Closed-not-merged; its commit is #28 commit 2. | No image durable env at `launch.sh:309`; `--keep-gib 0` does not govern image state. **no user** in this family — an image-restart selection cannot serve a text-retention state; closed into #28. |
| **#25** Interleave resident text decode with chunked prefill · open · `c4f649fb340cdebe78ce84ef4eedf22b4d0b7fd1` · 4 files +402/−3 | `engine/server/serve.cpp` `prefill_decode_enabled()` and `DSGB10_ORDINARY_PREFILL_DECODE=1`: interleaves an already-streaming text request with chunked prefill. | Opt-in; no dependency. Census records #25 1/1 failing hunks on our pin (`README.md:2778`). | No env at `launch.sh:309`. **no user** for this audit — the diff holds no checkpoint-retention code, so a retention user cannot arise; it is an overlap with `picom-census-interleave` (#11/#38), and that item owns its user. |
| **#26** Add opt-in tail rendering to preserve 1017 cache reuse across thinking changes · open · `8bafb90250a4c721657c2aa0aea1ba57eba25cd9` · 3 files +262/−5 | Frontend render only: `frontend/src/encoding.rs` `RenderEffort` and `encode_tail`, `frontend/src/main.rs` `--experimental-tail-cache-render`, `frontend/src/server.rs` `allow_tail_cache_render`. Renders a turn tail for unmarked 1017 requests so a thinking change keeps a prefix. | Opt-in; no dependency. Not a checkpoint. | `--encoding 1017` is passed at `launch.sh:461`, but the flag is not (`:451-466`). **needs a boot**, outside the retention count — cell is `cached_tokens` plus answer quality on a thinking-toggle follow-up; reading cannot decide because the patch changes rendered prompt bytes and can change the answer. |
| **#28** Restore ordinary image prefixes from disk after RAM eviction or restart · open · `6c7dda9d89723cba0ebd7089f1deffa2931f4b1b` · 32 files +3,224/−77 | Durable **image** disk tier: `docs/engine.md` env block, `engine/model/durable_state.h`, `engine/server/durable_*`, `serve.cpp`, `service.sh`; envs `DSGB10_ORDINARY_IMAGE_PREFIX_CACHE=1`, `DSGB10_ORDINARY_IMAGE_DURABLE=1`, `_DURABLE_BYTES`, `_ASSETS_EPOCH`; 128 checkpoints and a 50 GiB reserve. Survives a process restart — the only restart-surviving behavior in the set. | Opt-in; no dependency. | `launch.sh:309` sets no `DSGB10_ORDINARY_IMAGE_*`; the `--disk-dir` at `:318,352` is the text spill tier, not the image store. **launcher change needed** only if adopted, at `launch.sh:309` or the recipe's `ANEDA_ENGINE_ARGS`; reclassified to `picom-census-image-prefix`, so this audit does not count it and leaves the call there. |
| **#29** Keep the selected text fork parent alive until the engine finishes · open · `c610f36f58c74ef0fa7ae7bfc6487b4b5e00dd7e` · 5 files +485/−39 | Frontend **text** fork lifetime: `frontend/src/session.rs` `pending`, `dependents`, `retired`; `frontend/src/server.rs` `PlannedText` and `text_terminal`; `frontend/src/engine.rs` `on_done`. Keeps the selected parent until the engine completes. | Always-on; no env, no dependency. | dsfront starts at `launch.sh:451-466`, and nothing in the launcher prevents a fork whose base request is in flight while its slot is released; `--keep-gib 0` is stop-time. **needs a boot** — cell is a concurrent fork/follow-up while the base is in flight, with base release and reuse. Reading cannot decide how often this arm's clients fork a live base. |
| **#30** Reuse the furthest valid resident checkpoint for text forks · open · `cdd195cbf3a4884fa3b7322bb723f0cf2d0881cd` · 4 files +366/−4 | Resident **text** alternates from the same connection: `engine/server/serve.cpp` `ordinary_text_alternates_enabled()` and `DSGB10_ORDINARY_TEXT_ALTERNATES=1`, `text_alternate()`; `engine/server/cmd.h` `kCmdTextCheckpoint`. | Opt-in; no dependency. | No env at `launch.sh:309`; the 32 GiB tier does not hold this alternate, which stays resident. **needs a boot** — cell is same-connection alternate reuse (two idle text branches on one connection). Reading cannot decide whether this arm's clients multiplex sessions onto one connection. |
| **#31** Prefer a deeper disk checkpoint for ordinary image continuations · open · `0be03c2ba333120a1e80b20c234db6b87cd1cb31` · 30 files +2,647/−43 | Deeper **image** disk checkpoint: `engine/server/serve.cpp` `ordinary_deeper_image_disk_enabled()` and `DSGB10_ORDINARY_IMAGE_DEEPER_DISK=1`; its four commits are #22, #24, #28, plus its own. | Opt-in; depends #28. | Same as #28: no image env at `launch.sh:309`, and the text `--disk-dir` at `:318` is not the image store. **launcher change needed** only if adopted, at `launch.sh:309`; owned by `picom-census-image-prefix` and not counted here. |
| **#32** Try a deeper spilled checkpoint for ordinary text forks · open · `04b0fe8b0e55676f416f708dee7db8d30adcea3d` · 13 files +1,111/−9 | Spilled **text** alternate from the same connection: `engine/model/spill.cpp` `state_stage_spilled_snapshot`, `engine/server/serve.cpp` `DSGB10_ORDINARY_TEXT_SPILLED_ALTERNATES=1`, `engine/server/cmd.h` `kCmdStageTextCheckpoint`. | Opt-in; depends #30. | The 32 GiB spill is active (`launch.sh:318,352`), and `--keep-gib 0` is stop-time. **needs a boot** — cell is a returning fork whose source is on disk (spilled), with `cached_tokens` and TTFT. Reading cannot decide whether the source is still spilled when the fork returns. |
| **#33** Retain one earlier text checkpoint for returning branches · open · `65c35ec9a8095856eeeb48bbe7a2ef0256b2073f` · 3 files +141/−6 | Keeps one earlier resident **text** window: `engine/server/serve.cpp` `ordinary_prior_text_window_enabled()` and `DSGB10_ORDINARY_KEEP_PRIOR_TEXT_WINDOW=1`, `retain_prior_text_window`, `shed_prior_text_windows`; `docs/operations.md`. | Opt-in; no dependency. | No env at `launch.sh:309`; the window is resident, so `--keep-gib 0` does not deny it. **needs a boot** — cell is an edited earlier branch returning to the session. Reading cannot decide the branch pattern or the reuse gain. |
| **#34** Reuse deeper text checkpoints when editing an existing session · open · `42f74e9114623fafbc9c248c5d24748ae1618ab6` · 15 files +1,587/−11 | Deeper **text** checkpoint for an existing session, resident or spilled: `engine/server/serve.cpp` `ordinary_existing_text_alternates_enabled()` and `DSGB10_ORDINARY_EXISTING_TEXT_ALTERNATES=1`. | Opt-in; depends #30 and #32 (commits `cdd195c`, `04b0fe8`). | No env at `launch.sh:309`; a spilled source would sit in the live 32 GiB tier. **needs a boot** — cell is an existing session editing to a deeper prefix, with `cached_tokens` and TTFT. Reading cannot decide whether an edit selects a deeper stored prefix. |

No row earns `already covered`. The launcher duplicates none of these behaviors: `--table-file`
(`launch.sh:457`) only wires a one-shot session table, `--hold-s 600` (`:447`) only covers a request
wait, and the stale-socket cleanup (`:363-365`) only removes sockets. None retains a KV or image
checkpoint, and the table section above shows why the "survives" comment is not coverage.

## Counts and recommendation

- **13 total**: #21–#26 and #28–#34.
- **Live checkpoint-retention set: 6** — #21, #29, #30, #32, #33, #34. Five are opt-in text
  checkpoints (#21 also has an always-on priority change); #29 is an always-on frontend
  fork-lifetime fix.
- **With a state that can arise on this arm: 6. Measured on this arm: 0.** All six have a
  launcher-visible state; seven rows are outside the live set: four image-prefix (#22/#24/#28/#31),
  one interleave (#25), one docs (#23), and one frontend render (#26).
- **Cross-restart users in the text family: 0.** `--keep-gib 0` keeps and takes back nothing
  (`docs/engine.md:1214`), a serve exit stops everything (`launch.sh:469-474`), and sparkrun owns
  restarts (`launch.sh:27-28`). #28's durable image tier is the only restart-surviving behavior,
  and it belongs to `picom-census-image-prefix`.
- **Stop-path cell (not a row):** one boot, two stops — an idle SIGTERM and a SIGTERM with an
  in-flight or held request — reading `session table: saved N` against `none saved` in
  `logs/front.log` and the container's exit status. Reading cannot decide it because the save
  depends on the container's stop grace and on how long axum waits for a generation already in
  flight.
- **Rows outside the live set**: image-prefix overlap 4 (#22, #24, #28, #31; #22/#24 closed and
  subsumed by #28), interleave overlap 1 (#25), docs 1 (#23), frontend render 1 (#26). #26 has a
  plausible independent user but is not retention and is not counted.

**Recommendation: adopt none now.** The text family's only user states are intra-serve eviction
and same-connection reuse, and none is measured here; the restart premise fails because the arm
deliberately keeps no sessions. If the owner opens a measurement item, #21 alone is the smallest
boot (it needs no same-connection multiplexing), then #30, #32, and #34 as one stack, with #33
separate. Any adoption is a separate owner item and a launcher or recipe edit; none is made here.
The heads also span bases: #33 is already on our `22a39ac2` pin, while the #28/#30/#31 roots sit on
`7c123ad4`; the census records failing hunks for only #25 (1/1) and #28 (1/5), and the other
retention heads are not in that apply matrix, so a per-head apply or rebase check remains part of
any adoption.
