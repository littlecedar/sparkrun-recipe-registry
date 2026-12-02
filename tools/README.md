# tools/

Stopgap measurement tooling for `sparkrun` recipes that the built-in benchmarking path
cannot reach, plus the DeepSeek-V4.1 artifact builders and the one shared module
(`synthetic_png.py`) that the measurement tools import. `safe_text.py` is the safety filter
that has to run *before* anything else here reads a log or a chat template.

Every tool here serves a live recipe lane or the tree's own documentation; nothing in this directory is archival —
retired-lane instruments are archived with their lane (e.g. `attic/ifm/k2_36b_arith.py`).
Disposition audited 2026-10-11; the standard-suite trio (`eval-suite.py`, `agentic-horizon-probe.py`, `horizon-analyze.py`) added 2026-10-15:

| tool | serves | relationships |
|---|---|---|
| `safe_text.py` | every lane's log/template handling | guard: `tests/test_safe_text.py`; run before any DeepSeek log or 400 dump is read |
| `pooling-bench.py` | `recipes/embed/` + `recipes/rerank/` | imports `synthetic_png.py` by sibling path; guarded by `tests/test_qwen3_vl_embeddings.py` |
| `../plugins/pooling_bench_framework.py` | the same two lanes, driven through a `sparkrun benchmark` profile | the `BenchmarkingPlugin` that runs `pooling-bench.py` as its subprocess; out-of-tree, so it loads via the clone's `sparkrun.plugins` entry point (see §plugins/); guarded by `tests/test_pooling_bench_framework.py` |
| `synthetic_png.py` | library for `pooling-bench.py` | also loaded by the same embed/rerank guard |
| `quality-battery.py` | `recipes/ds4/` benchmarks rig | imported verbatim by `recipes/ds4/benchmarks/run_benchmarks.py`; scoring kinds reused by `qwen4-quality-eval.py` |
| `build-dsv41-engram.py` | ds4 TP=2 lanes | still cuts the Engram tables from a repo that carries them (the open 1017 refresh path uses it); the bundled copy lives in `recipes/cybersec/mods/dsv41-engram-fetch/`, which **no shipped recipe mounts** as of 2026-10-17; guarded by `tests/test_dsv41_engram_builder.py` |
| `build-dsv41-combined.py` | cybersec arm 5 (the combined `littlecedar` stock it grafts onto) | shells out to `build-dsv41-engram.py`; reached through the launcher's `--stock-model` — the ds4 TP=2 arm now serves the 1017 pack and pre-warms `hub/dsv41-engram` instead; guarded by `tests/test_dsv41_combined_tool.py` |
| `longctx-cell.py` | ds4 SM121 survey arms (`recipes/ds4/README.md` section "SM121 survey arms") | one long-context decode cell: window ms/step over SSE content chunks, tok/s, aggregate tok/s, server-counted prompt tokens and retrieval needle; `--min-answer-tokens N` (default off) sends `ignore_eos` + `min_tokens` so the sample is a real N-step decode instead of the ~3 steps the "code only" question allows — needle becomes a first-200-character prefix check and the JSON carries `answer_tokens`/`decode_steps`/`ms_per_step` plus the flags sent, while `--task long-generation` swaps the question for "code, then a long continuation" (the fallback path when a server rejects or ignores the fields; vllm and sglang both accept them, sglang needs `--max-tokens >= N`). A long sample costs wall time at 1M context; the default body is unchanged. `--task varied-generation` (2026-11-19) is the high-entropy counterpart: the reply is a Python module of 16 functions and ends itself, because the report-prose continuation is a repeated word list that a drafter accepts almost perfectly and so measures draft-accepted throughput, not ordinary decode — run both shapes and report the pair. `--nonce TEXT` prepends TEXT to the prompt so a repeated cell cannot be served from a prefix cache: **a cached prompt reports a sub-second TTFT and would be read as prefill speed**, so every cold cell carries a fresh nonce and the per-run cache state (`reused=` on picom, `cached-token` on SGLang) is quoted beside the rate; the JSON also carries `finish_reason` per request. **The client's `decode_s` starts at the first content chunk, so on a streamed burst it can disagree with the engine's own accounting** (measured 2026-11-19: 190.69 tok/s client against `serve: req 3 … 512 tokens in 5335.5 ms (95.8 tok/s)` for the same request) — quote the engine's per-request line where the engine prints one and the client integral where it does not. **What each field counts, because one receipt's fields disagreed** (v1.3): `decode_steps` is the number of content-bearing SSE chunks, not tokens — an engine packing several tokens per chunk makes it fewer than `completion_tokens` (512 tokens in 220 chunks on the 2026-11-19 cold cell); `decode_s` is first content chunk to last; `ms_per_step` is `decode_s` over that window's gaps, so `decode_steps × ms_per_step` reproduces `decode_s` and `--selftest` fails if a bursty stub serve makes it miss by more than one step; `ms_per_step_gap_median` is the raw inter-chunk gap median beside it (18.3 ms against a 12.2 ms mean on the same request — a stream that flushes in bursts clusters its gaps at zero, so the median is not the step cost and must never be multiplied by `decode_steps`); `tok_per_s_median` is the median of `completion_tokens / decode_s`, i.e. the client integral, so it runs high against an engine line when the engine's clock starts before the first chunk arrives. `--completions` (default off) posts the plain prompt to `/v1/completions` with no `messages` array, calibrates against that prompt, and keeps every other flag's meaning — the only route a serve whose checkpoint ships no chat template answers (`/v1/chat/completions` is HTTP 400 there), and the report records `mode` plus `endpoint` so a chat receipt and a completions receipt cannot be confused. Guarded by `tests/test_longctx_cell.py`, `tests/test_longctx_cell_sample_lever.py` and `tests/test_longctx_cell_completions.py` |
| `vision-cell.py` | any OpenAI-compatible serve with image input (ds4 both arms; `recipes/ds4/PICOM-VS-KNAPCIO.md`, "Vision") | what an image costs and whether the answer is right, on bytes the tool renders itself: three 512×512 PNGs (a red circle; a blue square left of a yellow circle; the word SPARK in a 5×7 block font) written into `--outdir` with their sha256, then per image a graded question at temperature 0 × `--runs` (default 3, latency median), one description request, and one **text-only** request of the same question whose prompt-token count gives the image's token delta. Invocation: `tools/vision-cell.py --base-url http://HOST:8000 --api-key-env PICOM_API_KEY --outdir <receipt> --image-id <digest>`; writes `<outdir>/vision.json` plus the PNGs and exits 1 only on a transport error. The trap it was written against is the one that hid this cell for weeks — "the path answers" read as a cost and a quality measurement: correctness is reported per image against a key and never gated (a wrong answer is a finding about the model), and the whole `usage` object is recorded so an engine that counts image tokens inside `prompt_tokens` and one that names them separately are both readable. `--selftest` runs a stub serve that proves a wrong answer fails its key and that the fixtures are byte-deterministic. First measurements with it and `longctx-cell.py`'s new flags: `head:~/benchmarks/lc-vision-20261119/README.md` |
| `h2h-client.py` | the head-to-head campaign's extra quality cells (GLM-Flash house; Beam house+BFCL; a base serve with no chat template) | one stdlib dispatcher over the shipped instruments: `--cell house4096` runs `quality-battery.py --tier both --max-tokens 4096` (the serve's own thinking mode, no `chat_template_kwargs`), `--cell house-bfcl` adds `bfcl-eval.py --json` for the per-category table, and `lc-1m` / `lc-128k-c5c10` pass through to `longctx-cell.py` with `--image-id`. `tools/run-arm.sh` calls it through `ARM_EXTRA_CLIENT` as `--base-url http://$NODE:$PORT --outdir $L`, so no cluster address rides in a queue row, and the served id comes from `/v1/models`. Receipts land in `<outdir>/client/` because the standard branch already writes `house.json`/`ladder.json` at the arm root — a client writing there loses the suite's own cell; `client.json` names the image (`ARM_IMAGE_ID`, `<arm>/image.txt` fallback), the model and every step's rc, and a house leg whose replies are all transport errors exits 2 (`quality-battery.py` itself always exits 0). `ARM_RECEIPTS_ROOT` decides `<outdir>`, so an operator reads the campaign receipt's `measurement_dir` to find it. `--cell completions` is the one cell that speaks `/v1/completions` instead of the chat endpoint: use it when the serve's model has no chat template (a base or researched checkpoint), where every chat-completing instrument here returns nothing; it sends a fixed prompt set (a file, or a built-in set carrying a deterministic continuation) both non-streaming and streaming, and records text, `usage` counts, wall time, TTFT and tok/s per prompt — an empty `choices[0].text` exits 5 and a non-200 exits 4 with the status and body printed, because a serve that returns nothing has not measured zero tokens; guarded by `tests/test_h2h_client.py` |
| `needle-haystack.py` | ds4 1M lanes (any long-context boot) | guarded by `tests/test_needle_haystack.py` |
| `qwen4-quality-eval.py` | qwen4 W3 labquant comparator | scoring kinds from `quality-battery.py`; self-test only, no `tests/` guard |
| `jev-decision-bench.py` | `recipes/decision/jev-9b-decision-vllm.yaml` (JEV-9B scoring) | metric semantics mirror `tool-eval-bench` v2.8.0's decision plugin; self-test only, no `tests/` guard |
| `decision-tandem.py` | `recipes/decision/` CPU+GPU tandem probe | parses two tool-eval-bench decision reports' Full Trace and pools per-question distributions; self-test only, no `tests/` guard |
| `decision-ensemble.py` | the served clef+Kai ensemble (`/v1/systemone` proxy) | imports `decision-tandem.py`'s pooling rule so the served and analysed ensembles cannot drift; self-test only, no `tests/` guard |
| `omni-audio-probe.py` | omni decision arms that take a spoken state (`recipes/decision/zz-liquidai-d1-omni-2b-q8-systemone-llamacpp.yaml` is its first user) | sends one `/v1/systemone` case twice — the statement as text and as a base64 WAV `input_audio` part — and compares the typed answers; the acceptance cell asks a `type:choice` question (so `--expect` can hold or miss) and a `noul` cell records the probability and its direction, because the endpoint answers noul with a number, never a label; a non-200 audio cell carries the endpoint's own body into the result and prints it (`d1-Omni-2B` answered this build with a token-count 500, not a decision); proves acceptance and text/audio consistency, never transcription fidelity; `--selftest` covers both answer shapes plus agree, disagree, audio-400, audio token-flood and a non-WAV fixture; no `tests/` guard |
| `audio-asr-tts-probe.py` | speech arms served by llama-server (`recipes/liquidai/zz-liquidai-lfm3-audio-2b-llamacpp.yaml` is its first user) | three cells from one boot: `POST /v1/audio/transcriptions` on a known-text clip scored as a literal word error rate, `POST /tts` on the same sentence checked as audio (RIFF/WAVE, sample rate, duration, non-silence — not an HTTP 200), then that render back through the ASR endpoint as a round-trip WER; stdlib only, stdlib multipart; `--selftest` serves a stub that proves a transcript ignoring the audio fails, a paraphrased round trip crosses its threshold, silence is rejected and a `/tts` 501 surfaces its own text; no `tests/` guard |
| `threejs-render-check.py` | 3D lane arms whose deliverable is a single-file Three.js scene (`recipes/3d/zz-qwen35-4b-3d-coder-q4km-llamacpp.yaml` is its first user) | drives headless Chromium over the DevTools protocol with a stdlib WebSocket client — no npm, no Puppeteer — and reports three mechanical facts per document: no page exception or console.error (duplicate `const` is the card's stated failure mode), non-zero WebGL draw calls with non-zero vertices from a hook wrapping `drawElements`/`drawArrays` before the page runs (so the model's variable names do not matter), and every module specifier being the pinned cdnjs core URL (addons, `examples/js`, other CDNs and bare specifiers fail); batch mode scores a JSONL of replies, which is how the 213 validation prompts of `ccore/ThreeJS-3D-Scenes` are graded; a fenced reply is unwrapped and prose length recorded (`stripped_fence`, `prose_chars`) so a model that explains itself reads as a delivery habit, while prose with no `<html>` still fails; it never looks at the picture, so a cube passes a cathedral prompt and visual fidelity stays a human/reference-render question; `--selftest` is a control pair (known-good cube passes; duplicate `const`, empty scene, addon import fail) needing Chrome and network for the pinned module; no `tests/` guard |
| `vl-arm-probe.py` | vision arms served by llama-server (`recipes/liquidai/zz-liquidai-lfm3-vl-2b-llamacpp.yaml` and the omni arm are its first users) | measures what an image costs rather than whether the answer is right: the same prompt with and without a picture gives the image's token delta, the engine's own `timings` give image-vs-text prefill and decode, `/props` gives `n_ctx` headroom, and an optional `--serve-log` parses llama.cpp's `model size`/`KV self size`/`model buffer size` for the footprint cell (absent log → `not_provided`, never an estimate); acceptance is a non-blank reply, which a model that ignored the image also passes — stated in the tool and in the lane; fixture from `tools/synthetic_png.py`; `--selftest` covers the token delta, the ratio arithmetic, blank reply, image rejection and a dead endpoint; default `--max-tokens` 512 and a reply whose `content` is empty while `reasoning_content` is not is reported as an **instrument warning** (budget used, reasoning length, finish reason), not a failed arm — the first VL boot lost its answer to a 64-token budget and the probe blamed a healthy serve; empty content with empty reasoning still fails; no `tests/` guard |
| `decision-ladder.py` | `recipes/decision/` arms (the concurrent ladder; `/v1/systemone` plus JEV's `/v1/completions`) | replays the vendored Typed Decisions split at c 1/2/5/10; reports **req/s** and decisions/s, never t/s; a failed cell exits 1; guarded by `tests/test_decision_ladder.py` |
| `bfcl-eval.py` | `recipes/explore/` tool-calling models (BFCL v3) | port of BFCL's official AST checker; guarded by `tests/test_bfcl_eval.py` |
| `agentic-battery.py` | the ds4 engine comparison (any agentic serve) | thirteen multi-step read/patch/verify tasks in two tiers (8 easy, 5 hard: four-module helper extraction with an import-cycle check, a shell-visible rounding bug, an edge-case table, a socket-stub client, a golden-output regression), seeded into `.scratch/agentic/` and graded offline by hidden `unittest`/string/AST/socket/subprocess checks and never a judge; three minimal tools and non-streaming requests, so SGLang's complete `tool_calls` and picom's assembled streamed deltas read as one shape; `--tier`, per-task `wall_s`/tokens/turns/tool-calls, resumable `summary.json`, and a `--selftest` that proves every task red unsolved and green under its reference patch; guarded by `tests/test_agentic_battery.py` |
| `eval-suite.py` | every lane's standard evaluation pass (the SOP) | drives `quality-battery.py`, `needle-haystack.py`, `bfcl-eval.py` and the ds4 hard tier against one live endpoint, then the horizon probe; `--selftest` |
| `agentic-horizon-probe.py` | long-horizon agentic arms (ornith lane; any agentic serve) | writes `<out>.jsonl` + `<out>.jsonl.summary.json`; `--selftest` |
| `horizon-analyze.py` | the horizon probe's JSONL arms | prints the per-arm loop/degradation summary; used by `eval-suite.py --checks horizon` |
| `humanizer-measure.py` | the **rewrite-integrity instrument** — any arm whose job is to rewrite text without changing its facts (`recipes/media/humanizer-12b-q6k-llamacpp.yaml` is its first shipped user) | 20 fixed drafts × 2 samples through `/v1/completions` with a byte-exact prompt (fingerprint `cc51d66b4c593fbe`) and a deterministic sampler; reports fact-diff, formatting-drop and wall-clock per 1k output tokens. Recovered verbatim from the 2026-10-14 receipt so the 2026-10-22 quant tiers compare against the archived bf16 baseline on one scale |
| `humanizer-analyze.py` | the scorer of the same instrument | re-imports the drafts from `humanizer-measure.py` rather than from a receipt, and re-scores any arm's `results.json` — that is how bf16 / Q4_K_M / Q6_K were compared; guarded with the recipe by `tests/test_humanizer_measure.py` |
| `cache-audit.py` | the fleet `sparkrun` runtime-cache (every lane's compiles) | registry-level, not lane-level: maps each cache tree to the recipe that owns its leaf key, so "which of these 99 trees is stale?" is a command and not a hand-derivation; `--selftest`; guarded by `tests/test_cache_audit.py`; policy and reclaim list in `mad-science/STORAGE-POLICY.md` |
| `refresh-sweep.py` | every lane's pins (the CI refresh gate) | registry-level like `cache-audit.py`: surveys recipe `model:`/`model_revision:`/`container:` lines, the mod/launcher revision pins and the Dockerfiles' `ARG BASE_IMAGE`/`FROM`/`ARG <NAME>_REF` build inputs against Hugging Face, Docker Hub, ghcr and GitHub, plus the dedicated llama.cpp fork-vs-upstream section; `--apply` moves containers only; `--accept-file` declares deliberate holds and a dead entry gates as `stale-acceptance`; guarded by `tests/test_refresh_sweep.py`; needs network and exits 2 without it |
| `upgrade-picom.sh` | the two ds4 images this registry builds (`dgx-picom-ds41f`, `aneda`) | builds `Dockerfile.<image>-ds41f` on a **named** GB10 node (the host is an argument; the file carries no address), probes the binaries on the image, pushes the fixed tag `ds41f-<short7>`, proves the digest anonymously pullable, then moves the pin sites and runs `tests.test_ds4_recipes`; the fingerprint (`sha256` over the sorted `sha256sum` lines of the Dockerfile plus the patch files its `COPY … /tmp/` line names) is recomputed by the image's own build stage and carried in `littlecedar.build-sha` + `/opt/picom/build-sha`, so `already at target` is provable and a changed series cannot rebuild under an old pin; `--dry-run` reads and classifies without a write, `--print-fingerprint` is the offline hook; guarded by `tests/test_upgrade_picom.py` |
| `diarize-score.py` | the CPU diarization arm (`recipes/media/zz-pyannote-community-1-diarization-cpu.yaml`) | DER + its three components and JER over RTTM or the server's own `segments` JSON; exhaustive speaker-permutation mapping, ±collar exclusion, `--overlap score\|exclude`; `--fail-above` turns the arm's pre-registered DER bar into an exit code; guarded by `tests/test_diarize_score.py` |
| `diarize-fixture.py` | the same arm's ground truth | two committed-nowhere, byte-deterministic synthetic layouts (two-speaker turn taking; three-speaker with an A+B overlap) plus `--splice` to turn two single-speaker recordings into a labelled dialogue; `--check` re-derives the bytes and compares sha256; guarded by the same test file |
| `enable-io-uring.py` + `enable-io-uring.sh` | the **fleet's Docker daemons**, for the b12x parity route (`mad-science/DEEPSEEK.md` §17) | the only tool here that changes a machine rather than a recipe: ships a copy of the engine's default seccomp profile with `io_uring_setup`/`io_uring_enter`/`io_uring_register` (425/426/427) allowed, points `seccomp-profile` at it and restarts Docker — per node, refusing any node with a running container; `--probe-only` changes nothing; guarded by `tests/test_enable_io_uring_tool.py` |
| `task-queue.py` | the research programme's scheduling (any lane's queued work) | registry-level like `cache-audit.py`: weighs `mad-science/queue.json` by the owner's blocking policy and orders it by model-priority tier; the protocol is `mad-science/QUEUE.md`; `lint` holds the register's preparation rules too (`prep_stale`, `unprepared_boot`; `--jobs <evidence>` compares running rows with a census's containers), and refuses a board whose title is older than the committed one, because a tick fixes its census before taking the board lock and can publish a whole-file rewrite that reverts a fresher board (three times on 2026-11-06, `15:00 → 13:56` and `15:49 → 15:28` measured); guarded by `tests/test_task_queue_tool.py` |
| `board-census.py` | the status board's hourly census (any tick) | read-only fleet probe: per node containers, volumes, listeners, root avail/used, memory, boot, ring counts and serve readiness; head unit states, lease ledger, campaign state, register sha. Writes `.local/board-evidence/<ISO>.json` (synced, so deltas survive a host change) and reads the previous file for deltas; one unreachable node is one `{"error": …}` row, never the census. Costs six ssh hops and one in-container exec per rank; guarded by `tests/test_board_census.py` |
| `board-render.py` | the status board's body (any tick) | renders the whole `STATUS.md` from evidence + the previous evidence + `queue.json` + `git log` over the 24 h before the census: a plain `# Board` title with the generation stamp in an italic subtitle, the templated `In flight` keys plus one row per live lease and node, the `Work Queue` via `board_rows`/`graph_body`, and `Completed Work` rows newest first from the rolling day (never the shorter base interval). Every direction word and headroom figure is computed from the parsed deltas, never written; the body is refused when it fails the same `lint_markdown`/`address_problems`/`inflight_problems` guards `publish` applies; guarded by `tests/test_board_render.py` |
| `board-tick.py` | the single entry point the user timer and the omp extension both run | takes `flock(LOCK_EX\|LOCK_NB)` on `.local/board-tick.lock` (kernel-released, so no stale-lock policy; a wedged holder is `fuser -v`), then census -> render -> `task-queue.py publish` -> pathspec commit -> `push-gate.py` -> push. **Gated** (owner direction 2026-11-22): it runs only when a session mark exists (a declared `.local/fleet-window.lock` or a live lease in `.local/fleet-leases.json`) or the worktree register's sha256 changed since the last census evidence; otherwise it writes `skipped:idle` and exits 0 with no census, render, publish or commit. **A session mark alone is not a publish** (owner direction 2026-12-02): the census and render always run, but the commit and push wait for the register's sha256 to differ from the last board commit's, or for that commit to be an hour old (one `published:heartbeat`), so a held window commits at most hourly and a young unchanged board writes `rendered-not-published`. `--force` publishes regardless, `--dry-run` renders only. Busy prints the holder and exits 0; a peer-moved board is `refused:peer`, exit 0, no push. Appends `{at, pid, outcome, model_calls, summaries_written, rows_changed, census_stamp, register_sha, reason, board_sha}` to `.local/board-tick.jsonl`; `--needs-summary` prints the stale-summary count and takes no lock, which is how the tick decides whether to spawn a model at all. `--no-push` stops after the commit. Committed 100755 (the extension runs it as `argv[0]`); guarded by `tests/test_board_tick.py` |
| `run-arm.sh` | any **campaign arm** (boot -> measure -> teardown, one call) | the lifecycle half of an arm, as opposed to `eval-suite.py`'s instrument half: boots the recipe on one node, resolves the container and task id, arms `boot-watchdog.py`, waits for `/v1/models`, runs the ladder and the standard suite with `--skip-run`, then **stops the task and re-counts containers and volumes on both free nodes unconditionally** -- including after a failed benchmark, which is when a stopped chain is easiest to miss. Written after a 122B arm finished both benchmarks and idled `.30` for 18 minutes because the ad-hoc chain had no stop step; the exit status names the step that failed (2 ladder, 3 suite, 4 never ready, 8 **refused before launch**, 15 **window guard not armed or lost** — the window's stop rule is the guard, so an arm may not read readiness or measure cells without it; 16 **pinned body not `complete`**). Before the launch it also runs `sparkrun model-cache inspect <model> --revision <pin>` on the first host and records the raw output in `cache-inspect.txt`: `incomplete` or `unavailable` refuses at 16 with the body, revision, status and checked/missing counts named, and `unverified` (no saved manifest yet) gets one `model-cache resolve` (a JSON manifest, no weights) and a re-inspect — still unverified warns with the cause and proceeds, because a gate that refused every manifest-less body would be switched off within a day; `ARM_REQUIRE_COMPLETE_BODY=1` makes that refusal too. It also **also refuses (rc=8) a ladder whose c10 rung would run over fewer than ten slots** unless `ARM_OPTS="-o parallel=10"` raises the grant or `ARM_ALLOW_FEW_SLOTS=1` waives it: the same arm read 135.97 t/s at `parallel: 8` and 176.30 at 10 an hour later (2026-11-03), so the rule became a gate. **The readiness ceiling is a knob** (`ARM_READY_TIMEOUT`, default 2250 s -- the old literal of 150 polls x 15 s): the poll count is derived from it and `ARM_POLL_SLEEP`, and the rc=4 line names the effective ceiling, because GLM-753B's own measured TTR is 2538.9 s (`recipes/glm/README.md`) and the old hardcoded ceiling recorded a boot that was still legitimately loading as "never ready". A launch refused because another run still holds the host ("Execution resources are busy") is retried up to three times while the claim clears, instead of being recorded as a cell. A claim still held after the third attempt exits **18** (`ARM BUSY`, evidence `<receipt>/claim-busy.txt`) so a driver retries later instead of recording a failed cell, and a launch that produced no container releases its own launcher and waits for `sparkrun daemon resources list` to empty before exiting (`<receipt>/claim-release.txt`, which says `STILL HELD` and names the holder when it does not). A declared window (`.local/fleet-window.lock`, or its legacy `.scratch/` twin) refuses the boot with exit **19** before anything is launched — stale and unparseable locks included, the ledger's rules — and the window's own owner passes `ARM_ALLOW_DECLARED_WINDOW=<reason>`, recorded in `<receipt>/window-override.txt`; a human `sparkrun run` typed directly is outside this repo and is named as the remaining gap in `campaign/DESIGN.md`. **Run it from the head, not a workstation**: it passes `--cluster WOPR` and `WOPR.yaml` exists only on the head, whose clone is the one to launch from — from anywhere else sparkrun exits first with `Error: Cluster 'WOPR' not found` and the arm fails in about eight seconds (measured 2026-11-03). Receipts go to `~/benchmarks/tp12-<date>/<arm>/`; guarded by `tests/test_run_arm_tool.py`, whose negative controls delete and indent the stop line to prove the teardown assertions are live. **Its committed mode is part of the contract**: the campaign runs the path as `argv[0]`, so `tests/test_executable_modes.py` reads `git ls-tree HEAD` and fails on anything but 100755 (d6fae84 shipped 100644 on 2026-11-08 and only a local chmod hid it); `tools/push-gate.py` runs that check before every push |
| `run-arm.sh`'s cache trap | **any arm re-run in the same cwd** | sparkrun keys benchmark state on the run's identity and, on a match, prints `Prior benchmark state for <id> is COMPLETE - re-emitting its recorded results; no requests will be sent`, writes no per-cell artefact, and still exits 0 — so a receipt can carry the previous boot's cells under a new timestamp (two boots on 2026-10-30 did exactly that, 07:12 and 07:54). `run-arm.sh` now passes `--fresh` to all three `sparkrun benchmark` invocations and sets `rc=7` with a `REPLAYED, NOT MEASURED` line if the header still appears. Verified on hardware 2026-10-30 09:16: `bench_2f1db32c19c9` already held `status: completed` from the 06:51 run on the same node, and the re-run wrote fresh `runs/*.json` at 09:17 with `grep -c "Prior benchmark state" ladder.log` = 0. Read a receipt's mtime and that grep before quoting a cell |
| `head-boot.sh` | every `run-arm.sh` launch, because sparkrun only launches correctly from the head | the remote wrapper around `run-arm.sh`: the head is `${SPARKRUN_HEAD_HOST:-${WOPR_HEAD_NODE:-}}` with no default (a tracked file carries no address), "already on the head" is decided by resolving the head and comparing it with `hostname -I` rather than by comparing a hostname to an address, and the remote checkout is `${SPARKRUN_RUN_FROM_DIR:-$HOME/src/sparkrun-recipe-registry}` on the head while the local branch uses this script's own directory. Arguments pass through quoted with `printf '%q'`, `-n` prints the ssh command instead of running it, and an unset head or a failed resolution exits 2; guarded by `tests/test_head_boot.py` |
| `stage-audit.py` | every campaign arm, before it costs a window | proves an arm can launch: the pinned image resolves by digest on the free nodes, the pinned revision's **recursive** entry count matches upstream's, and its largest weight is over 1 MB by `stat -L`. Repo presence is not readiness — four partial snapshots on 2026-10-29 each burned a boot — and both traps are encoded here: a retagged image has an empty `Digest` column, and `du`/`ls -la` on an HF cache measure link paths, not bytes. **Presence is resolved, not directory-sized**: on 2026-11-08 `du -sb` on a pool snapshot read 8,179 B for a complete 442.87 GiB body while `find -L <snapshot> -printf '%s' \| awk '{s+=$1} END {print s}'` returned the Hub figure byte for byte — and where the repo is a cache checkout at all, `hf cache verify <repo> --revision <sha>` (rc=0, `All checksums match`) is the definitive check. **The walk is now a summary, not the gate**: `sparkrun model-cache inspect <repo> --revision <pin>` compares the saved manifest's per-file identity and exact sizes against the pool and is the declared-vs-present gate (the walk answers "roughly how big is this tree", `inspect` answers "is this pin complete"), so a run that needs a verdict cites `inspect`; the manifest has to exist first (`model-cache resolve` then `import`), and this tool is kept for the arms whose repo has no manifest yet. Exit 1 lists the arms needing staging. **Pass `--manifest <path>` for any arm set that is not the tp12 campaign's file**: the default is that campaign's manifest, which every other session reads, and overwriting it to audit three arms cost this repo a 42-entry manifest on 2026-11-03 (restored byte-identically from a peer clone — same sha256 — because `.scratch` is neither tracked nor synced, so a peer's copy was the only one) |
| `next-arms.py` | the question `run-arm.sh` cannot ask: **what should be on the free nodes now?** | reads container counts over ssh, the `<arm>` receipts under `~/benchmarks/tp12-*` and the campaign manifest, then prints one `run-arm.sh` line per free node — filtered by `tp` (a TP=2 arm is never planned onto one node) and by an explicit `--skip` for dead arms — **one `--skip <arm>` per arm**, because the flag is `action="append"` and a comma list is one opaque token that excludes nothing while still printing an `excluded by --skip:` line that reads like it worked (measured 2026-10-30: comma form 8 unmeasured, repeated form 5). It also reads each arm's verdict **from the recipe itself** — `metadata.measured_rejected: "<date> — <reason> (<doc>:<line>)"` — so a refused arm is never planned and the plan prints `skip: <arm> (measured-rejected, <doc>:<line>)`, a negative the tree already paid for not being re-booted for a node window (the `zz-spark-x2.6-4b-int8-sglang` int8 boot, 2026-11-03). It lives in `metadata:` because that is a home sparkrun validates silently — the same key at top level is swept into `runtime_config` and answered with `suggestion unknown-top-level-key` — and not in a recipe comment, which `AGENTS.md` §Recipe comments refuses as provenance; **one marker per recipe**, a second is a contradiction and exits 2, and there is no separate skip file: the marker travels with the recipe, so a rename or a retirement to `attic/` carries the hold and deleting the recipe deletes it, which is why `stale-skip` is gone rather than dropped. What can still rot is the citation — a doc rewrite moves the line under a verdict — so every marker must parse and its `path:line` must be a **tracked** file at least that long, or the planner exits 2 with `stale-citation`. Nodes come from `--nodes`/`$STAGE_NODES` (no addresses in tracked text). Exists because `.35` once idled an hour with queue left; run it before every launch decision. Guarded by `tests/test_next_arms.py` |
| `queue-drip.py` | the loop the other two tools cannot be: between arms a free node idles until somebody notices | runs `next-arms.py` on the nodes this session is allowed to use, launches the plan, and repeats. It never decides which nodes it may touch — that is this session's own **untracked** `.local/fleet.yaml` (`research:` list, `skip:` for dead arms, `poll_seconds`), because a tracked file may not carry addresses; an unreadable or empty `research:` is an error, never "nothing to do", and an unknown key is refused so a typo cannot read as an idle fleet. Five gates precede a launch: `.local/fleet-window.lock` (plus the legacy `.scratch/` path, because a lock under `.scratch` never syncs) (a declared window outranks an idle node), an **active campaign** — the director holds hosts through live leases in `<CAMPAIGN_ROOT>/state.json` and never writes the lock, so the roots come from `--campaign-root` and the head's `~/.config/sparkrun-campaign.env`; a leased host or one awaiting a reap is not free, and campaign state that cannot be read is a refusal (exit 2), never a free node — the **fleet lease ledger** `.local/fleet-leases.json` (the current claim path: the director and `director lease` write it, this tool only reads it, a live record holds its hosts and is refused with the holder's name, an expired one holds nothing, a `fenced` record holds its hosts permanently — a production serve's ranks — and is refused by name, and a ledger that cannot be read is a refusal rather than a free fleet), `next-arms.py`'s receipt predicate, and its own `.local/drip-state.json` ledger — an arm launched a minute ago has a receipt directory with no numbers in it yet, so the receipt predicate cannot see it (pids checked with `kill(pid, 0)`, where EPERM is alive). `--once --dry-run` prints the plan; exit 3 is a window, a live lease or a fence holding every node. Guarded by `tests/test_queue_drip.py` |
| `bench-table-to-json.py` | any arm whose `sparkrun benchmark` printed a table and wrote no `--output` file (four on 2026-10-29) | transcribes llama-benchy's printed cells into `ladder.json`'s shape with a `source` field naming the log and stating the framework wrote nothing, so a receipt can carry machine-readable numbers whose provenance is checkable; `run-arm.sh` calls it when an expected output is missing. Guarded by `tests/test_bench_table_to_json.py` |
| `py-runtime-bench.py` | any executor whose interpreter we might change (the py314 experiment) | measures the **Python-side** serving work in isolation — pure loop, streaming-delta `json.dumps`, detokenize, request-body `json.loads`, asyncio scheduler — under whichever interpreter runs it, so an engine's gain can be bounded by what these pieces gain. Stdlib only; run it under each candidate with `--json`. Guarded by `tests/test_py_runtime_bench.py` |
| `boot-watchdog.py` | every boot on the shared fleet (any lane) | the keep-alive-masks-dead-serve defect (`21e5ec6`): endpoint `/v1/models` + in-container serve-pid liveness + `/proc/<pid>/io` deltas separate *loading* from *dead*, so no session sits on a boot that will never be ready. A death the probe observes — the child gone after it was seen alive, or `/tmp/sparkrun_serve.log` ending on a fatal line — is stopped on the second consecutive observation, no loading grace; a *failed* probe (`ssh`/exec error, no `LOGSIZE`) is `no_probe` and never counts, because a loading boot's endpoint is down too; `--dead-grace` (120 s) covers only a child never found, and `--stall` (600 s with no rank showing io, log or memory progress — 4x the 150 s worst silence measured over 46 healthy boots; group-scoped over every rank in the lease (`--rank NODE:CONTAINER`, repeatable) because a TP=4 rendezvous leaves rank 0 quiet while its peers stream shards, memory counts only past a 128 MiB floor so allocator jitter cannot mask a frozen boot, and an unprobeable rank is `no_probe`: it adds no progress and blocks the stall verdict) a live-but-frozen one (`--interval 10` from `run-arm.sh`, which also polls this pid so a dead boot ends the arm in one probe rather than its readiness loop (`ARM_READY_TIMEOUT`, 2250 s default)); evidence log, exit 3 = dead+killed / 0 = healthy. **The crash edge arms only on evidence the serve exists**: the pattern also matches plain `python` (2026-10-26), and a mod's short `pre_exec` hook matched, exited, and got a healthy boot stopped on `.35` (2026-11-11, ERNIE attempt 1) -- so a matched process arms the crash rule only once `/tmp/sparkrun_serve.log` is non-empty, and a serve that never logs falls back to the never-seen-alive candidate with its `--dead-grace` timer. **`--require-inference` is opt-in and guards the picom and aneda arms** (their `/health` answers ~90 s before the engine): `run-arm.sh` passes it for `recipes/ds4/*picom*` and `recipes/ds4/*aneda*`, and a manual launch of either must pass it too. Healthy then needs authenticated `/v1/models` **and** one tiny 2xx on the engine's own surface — `/v1/chat/completions`, else `/v1/completions`, else `/v1/embeddings`, else `/v1/rerank` (the `recipes/embed/` and `recipes/rerank/` pooling lanes serve only the last two), named in the check line as `inference=ok surface=embeddings` — so a `/health` 200 with nothing answering reads `loading`, never `healthy`, never exit 0: receipt `head:~/benchmarks/picom-bareh-20261120-head/watchdog.log` recorded `verdict=healthy` at t=1 s on a boot that could not answer, because picom's `dsfront` binds `/health` ~90 s before the engine. Bearer comes from `--api-key-file` — the host path first, then the same path inside `--node`'s container by `docker exec cat`, since the watchdog runs on the control machine, where that container path is absent. The shipped picom arms write **no** key and serve keyless (`PICOM_AUTH=0` by default, the network proxy fronts auth); only `PICOM_AUTH=1` creates the bearer at `/cache/runtime/picom/run/api-key` on rank 0, so the path matters only with auth on. A keyless engine on either front end answers `/v1/models` 200 and probes the same way, and when no key reads *and* the front end refuses a keyless `/v1/models`, every check reads `no_probe` with the attempted locations named — **never `healthy`, never a `/health` fallback** (field report 2026-11-20: the container path does not exist on the host). The trap is that keyless `/health` is only the front-end process listening, not readiness. Off by default, so every arm that does not pass it keeps its existing verdict. Guarded by `tests/test_boot_watchdog.py::HookIsNotAServe`, `::InferenceProbe` |
| `doc-census.py` | the documentation corpus itself — the live-zone entry points that state global counts | derives the four exactly-derivable counts (tracked recipes, test modules, benchmark profiles, `SKILL.md` dirs) and fails `--check` when `AGENTS.md` or `README.md` disagrees with the tracked tree; `--fix` rewrites the digits and derives the suite total by discovery under the project venv, rewriting both statements and printing each line it changed (and the root it is fixing, so an archive is never confused with the worktree); prints the per-zone census (files, lines, largest docs); guarded by `tests/test_doc_hygiene.py`; the zone policy is `AGENTS.md` §"Documentation zones" |
| `engine-exit-capture.sh` | every boot `run-arm.sh` launches (any lane) | runs **on the node**, armed before the launch, because an engine that dies during init takes its own stdout with it: sparkrun launches containers `--rm` (`auto_remove` defaults true, `orchestration/executors/docker.py:555`), so the daemon deletes one ~26 ms after its `die` event — measured on the fleet head 2026-11-08, where a `docker logs` started **on** that event already answered "No such container", and the marlin arm's two printed lines were lost exactly that way. On each `create` (scoped by `--filter label=sparkrun.recipe=<recipe>`, so a peer's boot on a shared node is untouched) it attaches `docker logs -f` by id; on `die` it appends the exit code the event carries to `<container>.die`. `run-arm.sh` harvests the files into `docker-<rank>.log` before the stop, and a host whose capture produced nothing says `# capture failed:` in `cap-<host>.log` — never an empty file that reads as "the engine printed nothing". The event client is restarted, not trusted: on the 2026-11-08 marlin lease the watcher reported `no container … was created in 5 s` because the first `read -t` timeout was read as a clean stream end (`rc=$?` after an `if`), while the boot was still loading; a stream that ends with no container now records docker's word and rc in `events.err` and restarts until the deadline, and `no-capture.txt` names the watch reason. The 5 s is the read poll interval, never the wait itself: a four-rank distribution creates its ranks minutes apart (2026-11-08: four ranks at 12:12:10, the relay carrying the stdout at 12:12:45), so the container is followed by its `create` event up to the deadline and the late-arrival plus bounded-failure pair is pinned by `tests/test_engine_exit_capture.py::LateAppearance`. Exits on its deadline (`ARM_READY_TIMEOUT + 900`), an idle window after every created container died, or the SIGTERM `run-arm.sh` sends at teardown; the watcher is its own `docker events` client, so that kill is not optional. Guarded by `tests/test_engine_exit_capture.py`, which runs the real script against a stub `docker` and keeps a negative control for both writes. **The serve text is no longer this row's job**: `run-arm.sh` harvests it with `sparkrun logs <cluster-id> -a -H <ranks> --cluster WOPR`, split per host into `logs/<host>-serve.log`; the capture remains for the stdout-at-die race and the exit/OOM attribution, which no log reader can answer |
| `mem-floor-probe.py` | a load-only boot that never serves (the Kimi `--load-format dummy` probe, any `--load-format dummy` arm) | samples every rank's `MemAvailable` through the load at `--interval`, keeps each rank's minimum and when it happened, folds the launcher's own floor lines (`available_bytes=`, `full_token=`, `MemAvailable`, `low memory`/earlyoom) from `--log`, and writes `mem-floor.json` plus the fixed `quality.json` envelope the measured set reads; fails closed — a lost rank, a task id that never appeared, or fewer than `--min-samples` rounds writes **nothing** and exits 1, because a floor built on partial data would read measured; armed before the readiness wait through `ARM_EXTRA_CLIENT_AT=pre-ready`; guarded by `tests/test_mem_floor_probe.py` |
| `ensure-sparkrun-plugins.py` | the head's sparkrun tool venv, for every Aneda relaunch | restores the registry's editable plugin distribution when a channel-moving `sparkrun update` recreates the tool venv and drops it: resolves the venv from the `sparkrun` launcher's shebang, reads the `sparkrun-recipe-registry-plugins` dist-info, and only when absent runs `uv pip install --python <venv python> --config-settings editable_mode=compat -e <clone>/plugins`; `--check` reports only (exit 1), exit 2 is fail-closed naming the launcher/venv it looked for; guarded by `tests/test_ensure_sparkrun_plugins.py` |
| `sparkrun-release-claims.py` | the head's relaunch automation, and any fleet session refused on a claim whose owner exited | reads `<config>/operations.sqlite3` and reconciles only the owners whose recorded pid + boot id + start tick is provably dead, through `sparkrun daemon resources reconcile <owner> --acknowledge-effects`; a live or unreadable identity is never touched; `--task <id>` exits 1, pid in the message, only for a live claim that provably blocks it (the `*` key, or a host in the job's recorded `hosts:` — no readable metadata means no provable block); `--dry-run` prints the plan, exit 2 is fail-closed on an unreadable store or a release that did not take; guarded by `tests/test_sparkrun_release_claims.py` |
| `fleet-fence.py` | any session reserving ranks for a production serve, or a launcher proving a node is open before a boot | the operator CLI over `.local/fleet-leases.json` (format owner `campaign/sparkrun_campaign/leases.py`): `fence <node>... --for <workload> --reason "<why>"` writes one permanent `fenced` record (idempotent; a repeat updates it in place), `release <node>...` removes only the record whose host set is exactly those nodes and appends the campaign's `fence_log` entry, `list` prints node/state/who/since/reason from the ledger, the window lock and `.local/fleet.yaml`, and `check <node>...` exits 3 when any is fenced — the gate a launcher calls before a boot. A `--for` workload starting with `production` needs `--force` to release; an unknown node, a missing or invalid ledger, and any subset of a multi-host fence refuse (exit 2); only `fenced`/`fence_log` are written (leases and every other key round-trip byte for byte), atomically with the day's first `.bak-YYYYMMDD`; guarded by `tests/test_fleet_fence.py` |

**A watchdog stop captures the serve log first.** `boot-watchdog.py` copies the container's
`/tmp/sparkrun_serve.log` into `serve-reaped-<container>.log` beside its own `--log` (first line:
size and mtime) **before** it issues `sparkrun stop`, because that stop removes the container and
`run-arm.sh`'s post-readiness harvest then finds nothing: measured 2026-11-04, an arm whose serve
died at t=32 s was stopped at t=43 s and reported `serve logs harvested: 0`, losing its rank-0
crash text. The capture is best-effort — a failed copy is logged with its outcome and never delays
or blocks the stop. **Its limit is one host:** a TP=2 arm's rank-1 container lives on the other
node, so only rank 0's log is preserved; `--node` names a single host and probing both is out of
scope for now.

**One shape is accepted as a stall, on purpose.** The `--stall` clock resets on io, log or memory
progress, and memory counts only past `MEM_PROGRESS_FLOOR` (128 MiB per check), because a bare
nonzero test resets on allocator jitter — one measured boot moved +548K, -598K, +1.29M and one
-90 MiB per check. A page-cache mmap fill whose per-check delta stays under that floor while io and
log are flat is therefore classified `stalled` at 600 s. No boot has been measured in that shape
(a real load moves ~282 MB per 10 s check), so the trade is recorded rather than paid for with a
weaker rule that would re-open the frozen-boot masking; `tests/test_boot_watchdog.py` pins both
sides of it.

**Three fields name what happened, not what the script assumed.** A stopped boot writes
`<receipt>/watchdog-verdict.txt` carrying the watchdog's own `verdict=` word (`dead` or `stalled`):
`rc=3` covers both, and a stall filed as a death blames the engine for a frozen probe (measured 753B
attempt 5). The appearance window follows the launcher rather than a fixed clock
(`ARM_CONTAINER_APPEAR_TIMEOUT`, 900 s default, with `ARM_APPEAR_POLL`), and it fails only when the
launcher is gone **and** no container exists — naming how long it waited — because a 129.6 GB pair
distribution took 340 s and the old 300 s window called it a failure while the boot went on to serve.
The harvest count enumerates `serve-*.log` and `serve-reaped-*.log` by name, so an arm whose only
surviving log was reaped reports 1, not 0. The stop trap is installed before the appearance loop and
kills the launcher pid as well as the task, so a launch abandoned there cannot outlive the executor.

## Contents

- [head-boot.sh](#headbootsh)
- [run-arm.sh pooling receipts](#runarmsh-pooling-receipts)
- [eval-suite.py (the SOP pass)](#eval-suitepy-the-sop-pass)
- [safe_text.py](#safe_textpy)
- [pooling-bench.py](#pooling-benchpy)
- [plugins/pooling_bench_framework.py](#pluginspooling_bench_frameworkpy)
- [quality-battery.py](#quality-batterypy)
- [build-dsv41-engram.py](#build-dsv41-engrampy)
- [build-dsv41-combined.py](#build-dsv41-combinedpy)
- [needle-haystack.py](#needle-haystackpy)
- [gate-37111.py](#gate-37111py)
- [qwen4-quality-eval.py](#qwen4-quality-evalpy)
- [jev-decision-bench.py](#jev-decision-benchpy)
- [decision-tandem.py](#decision-tandempy)
- [decision-ensemble.py](#decision-ensemblepy)
- [decision-ladder.py](#decision-ladderpy)
- [synthetic_png.py](#synthetic_pngpy)
- [bfcl-eval.py](#bfcl-evalpy)
- [cache-audit.py](#cache-auditpy)
- [refresh-sweep.py](#refresh-sweeppy)
- [diarize-score.py / diarize-fixture.py](#diarize-scorepy--diarize-fixturepy)
- [enable-io-uring.py / enable-io-uring.sh](#enable-io-uringpy--enable-io-uringsh)
- [task-queue.py](#task-queuepy)
- [upgrade-picom.sh](#upgrade-picomsh)
- [fleet-fence.py](#fleet-fencepy)

## head-boot.sh

**Every launch goes through it.** `run-arm.sh` refuses a host without the `WOPR` profile, but
nothing stopped an operator from running it on a worker; `head-boot.sh` is the wrapper that makes
the head the only place the launch can happen. It takes the head from `SPARKRUN_HEAD_HOST` or
`WOPR_HEAD_NODE` and refuses with exit 2 — naming both — when neither is set: a tracked file may
not carry an address, so there is no default.

**It knows when it is already there.** The head is resolved with `getent ahostsv4` and compared
against `hostname -I`; a match runs the sibling `tools/run-arm.sh` from this script's own
directory, so any checkout works. A resolution failure exits 2 instead of guessing. Otherwise the
remote launcher is `${SPARKRUN_RUN_FROM_DIR:-$HOME/src/sparkrun-recipe-registry}/tools/run-arm.sh`,
resolved on the head, and every argument is passed through to `run-arm.sh` untouched.

**`-n` prints the ssh command** — fully quoted and copy-pasteable — and exits 0 without
connecting. Guarded by `tests/test_head_boot.py`.

## run-arm.sh pooling receipts

**`run-arm.sh` requires the `WOPR` profile on the host it runs from**
(`~/.config/sparkrun/clusters/WOPR.yaml`, in practice the head). The profile carries both the
pool's `hf_cache` and `distribution.model.enabled: false` / `skip_fan_out: true`, and the script
launches with `--cluster WOPR` and never falls back to an anonymous cluster — that path fans the
weights out per node and measures a different arm. A host without the profile refuses by design,
with its own code and a "not a launch host" message rather than a model-shaped one.

**An arm whose workload id does not map back to a recipe is refused (rc=17).** `sparkrun status`
and `sparkrun logs <task id>` read a job record the *launcher* wrote under its own cache root
(`orchestration/job_metadata.py:807`; that root is `$HOME/.cache/sparkrun`, `core/config.py:29`),
and `api/_logs.py:748` is the reader that refuses when no record is there. A launch performed on
the node itself, or under the `HOME="$PWD/.local/sparkrun-home"` override, leaves the record over
there: the container still enumerates from its docker labels, so `sparkrun status` lists it with
`meta: {}` — no recipe, no hosts, no log reader — and the arm's own serve log cannot be read from
the driver. Once the task id resolves, `run-arm.sh` runs
`sparkrun status -H "$HOSTS" --cluster WOPR --json` and requires this workload's record to name
the recipe, the runtime and exactly its hosts; otherwise it stops the task, writes
`metadata-map.txt` (`state=not-resolved`, `reason=…`) with the raw JSON beside it, and exits 17
before any instrument is armed. Measured 2026-11-12: `sparkrun_764ef61b64791742_f150788fcb9d`
booted on one node **from that node**, record in its `$HOME`; the head and the workstation both
read `"meta": {}` for it and `sparkrun logs <id>` answered "No job metadata". Launch from the
head with the real `HOME` — the same place the `WOPR` profile lives.

**Every arm receipt says who killed the serve.** After the launch, `run-arm.sh` reads each lease
host's `journalctl -u earlyoom` over the arm's own window and writes `oom-watchdog.txt`: a
`# oom_watchdog=<state> … cgroup_oom=<container> evidence=<journal line>` header plus one
`<host> exit=… journal=ok|unreadable line=… view=host` line per host, and one `oom_watchdog:`
field into `house.yaml` when the arm wrote one. The four values are the contract —
`earlyoom-terminated` (the journal line names the process; earlyoom sends SIGTERM, so the engine
exits 143), `cgroup-oom` (a container `--memory` limit killed the serve — the docker `oom` event
`engine-exit-capture.sh` records AND no result artifact; with PID 1 `sleep infinity` the container
survives and exits 0, so no exit code exists), `clean` (readable journal, exit outside {137,143},
result artifact present) and `unknown` (a 137/143 with no journal line, an unreadable journal, or
no artifact — never a default to `clean`). `cgroup_oom=` names the capped container on every
header, so an `oom` on an arm that still measured stays in the receipt instead of being dropped
with the verdict. The campaign receipt carries the same verdict, read from the artifact, so a 143
death is attributable without opening `launch.log`. The gate's first production green on the pooling path
was taken on the healthy fleet revision: `.30` reads `role=mgmtd` with all three units active,
`.31`–`.35` read `role=client units=…-no-role … storage=active`, and every host verdict is
`pool-ready` (2026-11-08, receipt in `.scratch/pool-preflight-live-2026-11-08.txt`). Each row
carries `ts=` (UTC probe time) and `DF=` (used/size from `df -h /mnt/beegfs`); `DF` is evidence
only — a stale mount hangs, so `timeout 10` records `DF=timeout` and the units and ports still
decide the verdict.

An embed/rerank arm takes no chat suite, so `run-arm.sh` gives it a deliberately different receipt
from every other arm, and a consumer deciding whether the arm is finished has to read it by that
contract rather than by "a house file exists". A completed pooling receipt holds `ladder.yaml` (plus
the `ladder.json` sidecar sparkrun's exporter adds, `plugins/pooling_bench_framework.py` returning a
`json` payload), `ladder.log`, `house.log` — the human line, `suite: n/a (pooling arm …)` — and
`house.yaml`, the machine-readable statement of the same gap:

```yaml
suite: n/a
reason: pooling arm — the chat suite cannot address /v1/embeddings or /v1/rerank
kind: embed          # embed | rerank
ladder: ok
```

**It deliberately holds no `ladder.csv` and no `house.json`/`house.csv`.** The pooling framework's
`parse_results` returns `{"json", "stdout"}` and no `csv` string, and the exporter writes a sidecar
only for a format the framework handed it — so a csv here would be columns nothing measured, the same
reason the suite side is a statement instead of numbers: a pooling engine answers `/v1/embeddings` or
`/v1/score`, never `/chat/completions`, so the suite has no rows at all. **And a failed ladder writes
no `house.yaml`**, because the ladder's `rc=2` does not exit: a marker written unconditionally would
let a presence test read a pooling arm whose ladder died as finished, and the `ladder: ok` inside it
would be a false claim. So read the field when the question is whether the ladder measured, and read
a missing `house.yaml` as unfinished. The defect this replaced is measured, not hypothetical: three
`rc=0` pooling arms on 2026-11-04 (`qwen3-vl-embedding-8b-awq-4bit-vllm-b12x` and both
`qwen3-vl-reranker-*` arms) carried `house.log` only, so the campaign driver's ladder-plus-house
predicate re-attempted each of them. Guarded by `tests/test_run_arm_tool.py` `PoolingReceipt`, which
executes the branch against a stub `sparkrun` and carries controls that rebuild the pre-fix receipt
and a marker written without the ladder guard.

**The three shapes a campaign receipt can have — a driver must read the lane's shape, not one fixed
file list.** **Chat** arms (`*)`) write the ladder artefact (`ladder.yaml`, plus whatever sidecars
sparkrun's exporter adds) and `house.yaml` from the standard suite; **pooling** arms write
`ladder.yaml` + `ladder.json` and the `suite: n/a` marker above; **decision** arms (`*/decision/*`)
write `ladder.json`, `teb-decision.log` (the output of the lane's accuracy instrument,
`tool-eval-bench --decision-bench-only`) and a marker naming both. No marker carries a score
transcribed out of the log that measured it. The decision half was measured on 2026-11-04: four
finished arms (`clef-flash-decision-sglang` rc=0, `jev-9b-decision-vllm`, `jev-27b-decision-vllm`,
`zz-jev-9b-decision-coloc-vllm` rc=3) held `ladder.json` + `teb-decision.log` and no `house.*`, and
the same predicate re-booted them.

**Presence and value mean different things: the file says the arm finished, its fields say what the
work did.** A marker is emitted whenever its ladder artifact exists and is non-empty — and both
ladder writers emit incrementally, so a run that died partway leaves exactly that. The `ladder`
field is what distinguishes measurement from failure. A consumer reads these states, never one
derived from the other:

| receipt | meaning | driver action |
|---|---|---|
| no `house.yaml` | still running, or the ladder never measured | not complete — may re-attempt |
| `house.yaml`, `ladder: failed (rc=N)` | finished, **not measured** — the artifact is partial and is not a cell | may re-attempt; the boot itself need not be repeated |
| `house.yaml`, `ladder: ok`, `accuracy_status: taken` | measured, instrument scored | complete |
| `house.yaml`, `ladder: ok`, `accuracy_status: failed (rc=N)` | measured, **instrument ran and failed** | complete as a boot; the accuracy number is missing and re-booting does not fix it |
| `house.yaml`, `accuracy_status: not-taken — …` | measured, instrument cannot address this endpoint by design | complete for this lane |

The decision and pooling markers share this one convention: emission is gated on the ladder artifact
alone (a dead ladder's `rc=2` does not exit, so file presence must never mean "measured"), and the
`ladder` field carries the command's own exit status. `ladder: failed (rc=N)` is therefore the
re-attempt shape in both branches — the only state where re-running the arm is the right move.

**A llama.cpp arm's receipt states whether it offloaded (`llamacpp-offload.txt`, `rc=8` when
unproven).** The serve log's loader lines (`offloaded N/N layers to GPU` plus a non-zero
`CUDA0 model buffer size`) are the direct witness, but shipped recipes log at `-lv 3`, where
llama.cpp never writes them — measured 2026-11-12 on `.35`: a healthy 22 m 31 s boot's whole
serve log carried neither line. So the assertion falls back to the rendered `Serve command:`
line in `launch.log` and requires a positive `--n-gpu-layers`/`-ngl` there; an arm with neither
witness fails at `rc=8`, and a deliberate CPU-only arm declares `# offload: none` in the recipe
(the recipe side is guarded by `tests/test_llamacpp_offload.py`). A low tok/s is never evidence
of a CPU serve: the GSQ-RCO arm's Engram page churn dominates its rates.

**A quality client rides inside the arm (`ARM_EXTRA_CLIENT`).** A client started from another
process cannot share the serve: `run-arm.sh` tears the serve down unconditionally at the end of the
arm, and the client's load would pollute the ladder cells the arm is measuring. So the hook runs
after the recipe's own cells (ladder and suite/teb) complete and before the stop, with the serve
live, and only when `ARM_EXTRA_CLIENT` is set — unset is exactly the previous executor. The string
is shell-evaluated in the arm's scope, so it may use `$L`, `$NODE`, `$PORT`, `$SERVED`:

```sh
ARM_EXTRA_CLIENT='python3 tools/eval-suite.py --base-url "http://$NODE:$PORT" --outdir "$L/house"'
```

The hook also receives the launch facts as exported variables — `ARM_HOSTS` (the exact host list the
arm launched on), `ARM_RECIPE` (its tracked path) and `ARM_RECEIPT_DIR` (`$L`) — so a client script
derives the rank-0 base URL itself and a tracked row never has to carry a node address. Its
stdout/stderr land in `<receipt>/extra-client.log` with a closing `extra-client: rc=N` line, and the
same rc is appended to `house.yaml` when that marker exists — never manufactured, because an absent
`house.yaml` is what a receipt consumer reads as unfinished. For a **successful** hook the executor
also writes one `<receipt>/quality.json`: a `producer` block naming the `ARM_EXTRA_CLIENT` command
and a `client` mapping from each JSON file the hook wrote (its own `<outdir>/<stem>.json`,
`client/house.json`, …) to that file's parsed values. That is the fixed name the campaign and
`tools/next-arms.py` read as a client measurement; a failed hook, or one that left no parseable
JSON, writes none, and a truncated or empty envelope fails the content check. `ARM_EXTRA_TIMEOUT`
(default 1800 s) bounds a wedged client so it cannot hold a TP4 boot. **`ARM_EXTRA_CLIENT_AT=pre-ready`
takes the same command once the container resolves and before the readiness wait**, because the
post-ready hook has no moment on a boot that never serves: a load-only probe (`--load-format dummy`)
answers its fit question by diving through the parameter allocation and dying there (measured 2026-11-10:
four ranks killed by earlyoom at 4 % free, no receipt artefact on three attempts). The pre-ready arm
exports the same launch facts and runs after the executor has written `<receipt>/task-id.txt` and
`image.txt`, so the client can wait on both, logs to `extra-client.log`, and is reaped after teardown
with a bounded 60 s wait — a client still sampling
then is killed and its cell is absent, which reads unfinished, never measured. `tools/mem-floor-probe.py`
is the first client written for that slot. A nonzero client rc is recorded as the client's
result and never changes the arm's own status or cells. The hook receipt also carries `image.txt`
(the resolved container image id, from `docker inspect` on rank 0) — a local-only survey tag is not a
digest, so the receipt names what ran. `arm_opts.txt` beside it holds the effective `ARM_OPTS`
verbatim (or `(none)`), because a row's `env` reaches this script as environment and `-o …` is a
CLI argument: `docker inspect` cannot recover an override that produced the numbers, and a marlin
`--moe-runner-backend` trial on 2026-11-08 left no record of it. `ARM_OPTS` has two documented
forms: plain (`-o parallel=10`, word-split) and unit-separated (`$'\x1f'` between fields, each
field one argv entry, so `extra_args=--moe-runner-backend marlin` survives as the single value
sparkrun's `--option/-o` expects). The array channel fixes argv shape only. `-o extra_args=…`
is a vLLM-runtime convention: a recipe whose `command:` renders no placeholder for it accepts
the override and ignores it silently (reach rule: `AGENTS.md`, "Load-bearing contracts").
`arm_opts.txt` proves only what reached `sparkrun`; the authoritative check is the engine's own
`server_args` block in the arm's serve log. `ARM_RECEIPTS_ROOT` moves the whole receipt
to `<root>/<arm>` (a campaign owns its measurements); unset keeps `~/benchmarks/tp12-<date>/<arm>`. Guarded by
`ExtraClientHook` and `OverrideEvidence` in `tests/test_run_arm_tool.py` (ordering, unset no-op,
rc recording, timeout
bound, no fabricated marker).

**A declared window arms its memory guard (`ARM_WINDOW`).** The campaign exports a row's
`window` as `ARM_WINDOW` in the lease env; an arm with no declared window behaves exactly as
before. When it is set, the executor starts `~/benchmarks/<window>/mem-guard.sh <task-id>` in its
own session, then the per-rank trigger writers (`mem-sampler.sh`) on every lease host with the
window's own names: `TP4_DIR`, `TP4_TID`, `TP4_RANK`, `TP4_FLOOR_KB` (6291456) and `TP4_SLEEP`
(1). The arming sits immediately after `<receipt>/task-id.txt` and before the first readiness
sample, because a boot that dies in load never reaches a readiness verdict. Proof is
`<receipt>/guard-armed.txt`: `state=armed`, `tid=`, `pid=`, `start_utc=`, `script=`, `ranks=`,
`samplers=` and the guard's own `guard_line=guard start tid=<task-id> …`; `<receipt>/mem-guard.pid`
carries the pid and UTC start, and the executor checks `kill -0`. A live pid alone is not proof:
the line must name the task id the executor resolved. A missing or non-executable script, a spawn
that dies, a sampler that does not start, or no line for *this* task id within `ARM_GUARD_WAIT`
(default 10 s) stops `sparkrun stop <task-id>`, writes `state=not-armed` with the reason, and
exits **15** (11–14 already name preflight verdicts) before any readiness or benchmark cell. The
EXIT trap kills the guard pid after the task stop and reaps the samplers, so neither outlives its
arm. The live half is closed: `mem-guard-teardown-live-proof` ran three armed boots on the head and
its receipt (`~/benchmarks/mem-guard-20261122/run.md`) records the guard pid gone, no sampler left,
`state=armed` naming the task id, and the same after a stop issued out of band. `WindowGuard` in
`tests/test_run_arm_tool.py` pins the teardown against a stub guard that sleeps.

**And arming first sweeps the window's stale guards (`mem-guard-sweep.log`).** An attempt that
never reached its own stop leaves a guard and its samplers behind, and the next arm in the same
window inherits them — measured 2026-11-10, three guards alive under one window while only one task
had containers. A leaked guard cannot stop a future boot (it only ever stops the tid in its own
argv), but the processes and their ssh sessions accumulate. So before it spawns its own, the
executor looks for processes whose **argv carries this window's `mem-guard.sh` path as a whole
field** — the exact command it issues itself — and takes the last field as the task id. It leaves
alone: a guard whose task still has a `sparkrun_<tid>` container on any rank (a peer arm is
running), a guard for the task id it is about to arm, and any process that merely mentions the path
(`mem-guard.sh.bak`, another window's guard, a log tail). It kills only the rest, reads the process
state (`Z` is a death `kill -0` cannot see) and reaps that tid's samplers per rank by `TP4_TID`.
Every decision is appended to `<window>/mem-guard-sweep.log` as `swept guard pid=… tid=…` /
`left guard pid=… tid=… (containers live|this task)` / `swept sampler pid=…`, so what was removed
and what was spared is auditable after the fact.

**Three consumers read this, and only one of them lives in the repo.** The tracked planner
(`tools/next-arms.py`) reads the fields: `ladder: ok` beside a ladder that parses with cells counts
as measured, `ladder: failed (rc=N)` does not, and a truncated or cell-less ladder never counts
whatever else the receipt holds. The campaign driver's `have()` is a scratch script on the head that
still tests file presence and non-empty size only, so a driver can call a failed-ladder arm complete
until that script is rewritten (`driver-consults-skip-source` in `mad-science/queue.json`). A human
reading the table is the third consumer, and the only one that sees all five states at once.

**The two fields are independent readings of two different instruments, so every combination is
possible.** `ladder` reports the concurrency ladder; `accuracy_status` reports the decision bench
(`tool-eval-bench --decision-bench-only`). `ladder: failed (rc=2)` beside `accuracy_status: taken`
is therefore not a contradiction: the bench scored and the ladder died afterwards, so the receipt
carries an accuracy number and no cells. Each field means exactly what it says — never derive one
from the other, and do not invent a sixth state for the pair.

**A container's memory limit does not bound its GPU allocations on GB10, so no lane may be sized for a
container-bounded death.** Measured 2026-11-08 on a free node: a container launched with `--memory=8g
--memory-swap=8g` held **20 GiB** of resident CUDA while its cgroup reported `memory.max` 8589934592 and
`memory.current` 482091008 (anon 335241216), and it was not killed; the same shape at `--memory=4g` with
10 GiB of CUDA exited 0. Unified-memory GPU pages are charged to the driver rather than to the container's
memory controller, so `CONSTRAINT_MEMCG` can never fire for an engine OOM: a boot that overruns ends in a
**global** OOM (`oom-kill:constraint=CONSTRAINT_NONE,…,global_oom`) that picks its victim by `oom_badness`,
and the same day's quartet boot lost `ssh` and `NetworkManager` on `.30` that way while the engine's own badness
was ≈0 — its victim-table row read `75356775` total_vm against `28169` kB rss, because GPU memory is not in
RSS. It also took `user@1000.service` down twice that afternoon (`Main process exited, code=killed,
status=9/KILL`), and systemd's teardown of the user manager kills everything under it — every tmux session,
and every `sparkrun cluster monitor` or TUI that a shell on that host started — so run monitors and
interactive work from a node outside the boot set, or from the workstation; journald dropped 30225 kernel
messages in the second event, so a process absent from `journalctl -k` has not been shown to survive.
Before a quartet boot, prove the pool answers — but read the probe for what it is: `df -h /mnt/beegfs`
and a `timeout 5 ls` of a snapshot directory under it are **client-connectivity** tests, and the client
only retries within `connCommRetrySecs=600`, so a `df` seconds after mgmtd returns can still answer
`Communication error on send` on a healthy pool, and calling that "the pool is still dead" is the
instrument talking. The authoritative check is server-side — `systemctl is-active` on the mgmtd, meta and
storage units, the listening ports (`8008` mgmtd, `8003` storage) and the daemons' own registration lines —
because `beegfs-ctl` and `beegfs-check-servers` are **not installed** on this fleet (`/opt/beegfs/sbin`
holds server binaries only). A dead pool then presents as a launch frozen in `Planning: probing hardware,
querying cluster occupancy and model metadata…`, which is a fleet condition and not an arm failure. A unit
that refuses to start after an OOM kill is usually blocked by the stale `lock.pid` the kill left in the
storage or meta directory (found dated 12:07 after the 12:59 restart attempts): clear that first, and do
not read a failed start as a damaged payload — `/srv/beegfs/storage` measured 1,377,231,104,535 B and the
meta log still carried `Root directory loaded.` and `I got root`.
`sparkrun run --memory-limit`, and the portable `executor_config.memory_limit` behind it, exists and
bounds only the container's host-side anonymous memory: useful against a repack copy, never against the
weight load. `sparkrun run` has no `--oom-score-adj` channel either — only the API's `extra_docker_opts`
reaches `docker run` — so a recipe cannot even ask to be the kernel's preferred victim. The containments
that do work are host-side, and the owner ruled on them 2026-11-08 (`mad-science/TODO.md` §"Settled
questions" `#67`) — with one half superseded by measurement the same afternoon, and the finding is the
durable part: **a threshold cannot be the protection.** Live on all six nodes is
`-m 4,1 -s 100,95 --prefer '(vllm|…|python3|python)' --avoid '(beegfs|mgmtd|…|NetworkManager|syncthing)'`,
reverted from the recorded `-m 20,10` within the hour because `-m 20` (~24.3 GiB) would SIGTERM a
*healthy* quartet serve, which leaves the node ~5.7 GiB free; the dive from healthy to out of memory runs
~27 GiB/s over ~0.2 s, so nothing non-disruptive can fire first. What protects is `OOMScoreAdjust`:
`-1000` on the BeeGFS units' drop-ins (applied and read back on all six), the owner's `-900` on
`ssh.service`/`NetworkManager.service`, and the placement rule that needs no threshold at all — a
memory-overrunning TP4 quartet boot runs on `.31`–`.35`, never on `.30`, which is memory safety and not a
role, since `.30` carries BeeGFS management, meta and storage beside its normal worker duty.

## eval-suite.py (the SOP pass)

One live OpenAI-compatible endpoint in, one receipt directory out. Axes are chosen with `--checks`
(default `contract,house,needle`; add `hard,tools` for reasoning/tool-calling arms, `horizon` for
agentic ones): `contract` (`/v1/models` served id + `max_model_len` + one greedy completion), `house`
(the 19+18 battery), `needle` (32k / 128k / served max), `hard`
(`recipes/ds4/benchmarks/run_benchmarks.py` — GSM8K + ARC), `tools` (`bfcl-eval.py`; needs
`--bfcl-data-dir`, and a missing data dir is a `skip`, never a pass; its completion budget is
`--bfcl-max-tokens`, **default 4096** — bfcl-eval's own default is 512 and the leg passed none until
2026-10-17, which is why the first llama-cpp arm's `parallel` cells were answered inside a 512-token
budget), `horizon`
(`agentic-horizon-probe.py` + `horizon-analyze.py`).

The exit code is the verdict; `summary.json` and each check's raw artifact land in the receipt
directory. A truncated non-empty reply is a measurement, not an error. Perf is deliberately out of
scope — the SOP runs `benchmarking/concurrency-ladder.yaml` with `--skip-run` against the same boot.
`--selftest` proves every check's wiring against stub children and a socket mock (no model, no
network).

## safe_text.py

The serving API rejects any request whose `message.content` **or** `reasoning_content` carries
the raw image placeholder token with HTTP 400 `reasoning_content contains image special
token` — the request is refused, not sanitised, so a session that *reads* one byte of that
token out of a file loses its context. The token is the sequence

    U+003C  U+FF5C  "deepseek_image"  U+FF5C  U+003E

(U+FF5C is FULLWIDTH VERTICAL LINE — not the ASCII `|`). It arrives through file reads: an
image a harness serialises as text, a raw HTTP-400 request dump under
`~/.omp/logs/http-400-requests/`, or a chat template that stores the placeholder on purpose
(the upstream DeepSeek-V4.1 encoding file in `.scratch/ifm/upstream/sglang/.../encoding_dsv41.py`
is one such file). This tool never prints the token: it is assembled from codepoints by
`raw_token()`, and no shipped file in this tree contains the literal (guarded by
`tests/test_safe_text.py`).

**A byte-clean file is not a safe file.** A *decodable spelling* — the six ASCII characters
`\uff5c` between the `<` and `>` — holds no raw token bytes, so a byte scan says "clean", and
then the next `json.loads` on that object rebuilds the raw token and poisons the reader anyway.
Measured 2026-10-07: `.scratch/ds4/vision-hard/raw/B.1.jsonl` stored the serving API's 400 text
verbatim (via `json.dumps`) and killed a live agent session. So `--check` flags the spellings
too, `--scrub` removes them, and no shipped file may hold one (same guard file).

Four modes, one transform each:

- **escape** (default, read): every non-ASCII codepoint becomes `\uXXXX`/`\UXXXXXXXX`, every
  backslash is doubled, undecodable bytes become `\xNN`. Output is **ASCII-only**, so no input
  can carry the token through it.
- **`--unescape`** (write): the exact inverse, for the callers that need the raw placeholder
  bytes back — a chat template handed to a tokenizer, an HTTP body. Writes are tmp +
  `os.replace`, preserve mode/owner, and replace a symlink rather than following it (writing
  through one would rewrite the node's HF snapshot).
- **`--check`**: reports line:column of every raw token and the count of decodable spellings,
  exits 1 if either is present, and prints the *escaped* form, never the token. A
  missing/unreadable file is exit 2, never "clean". `--check-nonascii` adds advisory non-ASCII
  locations.
- **`--scrub`**: replaces every spelling (raw, `\uff5c`, `\U0000FF5C`, doubled backslashes)
  with `[deepseek_image]`, a marker with no delimiter and no backslash that stays inert through
  further decoding. Far narrower than `escape`: everything else is byte-identical, so a JSONL
  stays valid JSONL. Content-addressed (a clean file is not rewritten) and refused on a file a
  running process holds open — tmp+replace would strand a live writer (an omp session JSONL) on
  the orphaned inode; `--force` overrides. Use it on logs, session files, and dumps; use
  `--scrub -o`/stdin when you need a *readable* safe copy.

```sh
tools/safe_text.py --check ~/.omp/logs/http-400-requests/*.json   # locate, exit 1 on hit
tools/safe_text.py dump.json -o dump.safe.txt                     # ASCII-safe copy
tools/safe_text.py --unescape tpl.safe -o chat_template.jinja     # raw token back
tools/safe_text.py --in-place --unescape tpl.safe                 # rewrite in place
tools/safe_text.py --scrub record.jsonl -o record.safe.jsonl      # safe read path
tools/safe_text.py --scrub --in-place ~/.omp/logs/http-400-requests/*.json
```

Exit codes: `0` clean, `1` `--check` found the token (raw or decodable spelling), `2` the tool
could not run. The escape is the one trusted boundary: `escape()` asserts its own ASCII-only
output, `unescape()` raises on any backslash it did not emit *and* on non-ASCII input (which
proves the caller is holding a raw file), and all of it is covered by `tests/test_safe_text.py`
(44 tests, including negative controls proving the detector ignores ASCII-bar lookalikes, that
`escape()` is not an identity, and that a scrub leaves prose which cannot decode back).
Verified end-to-end on the real 400-dump artifact: 191427 bytes → 196412 ASCII bytes →
byte-identical unescape (sha256 match).

**Escaped at rest, raw at the call site.** A template that must *contain* the placeholder —
a VL request body, a tokenizer fixture, a chat template the campaign launches compare — is
stored escaped and unescaped only where it is used: `save_template(path, text)` /
`load_template(path)` in the module, or `--unescape` on the CLI. That keeps every checkout of
this tree free of the literal token (guarded by the test above) while the request still
carries the real bytes. Importable API: `raw_token`, `escaped_token`, `escape`, `unescape`,
`escape_bytes`, `unescape_bytes`, `save_template`, `load_template`, `find_raw_token`,
`contains_raw_token`, `find_token_spellings`, `contains_token_spelling`, `non_ascii_spans`,
`scan_text`, `scan_file`, `SCRUB_MARKER`, `scrub_text`, `scrub_file`.

## pooling-bench.py

`sparkrun`'s benchmarking frameworks (`benchmarking/*.yaml`, `framework: llama-benchy` and
`tool-eval-bench`) both drive `/chat/completions`, and a pooling engine has no chat endpoint.
**Neither can measure an embedding or reranker server, and the failure is not silent** —
measured 2026-10-15 on the installed stack (sparkrun 0.4.0, llama-benchy 0.4.0): against a
stub serving `/v1/embeddings` and 404ing `/v1/chat/completions`, `llama-benchy` exits 1 with
`Warmup failed: HTTP 404: ... does not support chat completions` and writes no result row,
so the same run through `sparkrun benchmark performance <pooling recipe> --profile
benchmarking/concurrency-ladder.yaml` reports `Task 1/4 failed` and then
`Error: Benchmark incomplete; schedule did not complete` (exit 1) having launched nothing it
could measure. (The *older* failure mode — a result file whose every metric is `null`, which
exported as a clean-looking table — is what `BenchmarkingPlugin.measured_nothing` exists to
reject: `sparkrun/api/_benchmark.py:1390-1398`, `benchmarking/llama_benchy.py:612-622`.)
Either way **no standard profile produces a pooling number.** This tool measures
`/v1/embeddings`, `/v2/embed`, and `/v1/score`; `plugins/pooling_bench_framework.py`
(next section) is the same instrument behind `sparkrun benchmark`.

Single file, stdlib only, Python 3.12+. Nothing here knows about hostnames or cluster
nodes — everything is a flag.

```sh
# Encoder: the INSTRUCTED chat form (see the note below before choosing a mode)
python3 tools/pooling-bench.py embed \
  --base-url http://<encoder>:8010 --model Qwen/Qwen3-VL-Embedding-2B \
  --mode embed-v1-chat --requests 100 --concurrency 8 --input-tokens 256 \
  --dimension-check 2048 --json-out embed.json

# Reranker: 1 query x 10 documents, fail loudly on a near-uniform score vector
python3 tools/pooling-bench.py rerank \
  --base-url http://<reranker>:8011 --model Qwen/Qwen3-VL-Reranker-2B \
  --requests 100 --docs-per-query 10 --concurrency 4 --fail-on-uniform

# Both servers, one request per shape, before measuring anything
python3 tools/pooling-bench.py smoke --base-url http://<encoder>:8010 \
  --model Qwen/Qwen3-VL-Embedding-2B --dimension-check 2048
```

**Why the mode flag exists and why it defaults to instructed.** On `/v1/embeddings` a plain
`{"input": "..."}` body takes a code path with **no chat template and no trained
instruction** — it returns plausible 2048-dim vectors computed from a prompt the model was
never trained on, while the startup log says the prompt prefixes loaded. Benchmarking that
path and comparing it to the instructed one is comparing two different models. `--mode` is
`embed-v1-chat` by default, every report prints the exact request shape plus a SHA of it,
and `embed-v1-raw` prints a warning. The client-side contract this encodes is written up
in `recipes/embed/README.md` ("Serving the encoder correctly").

**A 200 OK is not a pass.** The point of this over `curl` is the checks after the status
line: embedding dimension, two different inputs producing different vectors, the same input
twice producing the *same* vector, a near-uniform score detector, a rank-inversion check
against a built-in fixture whose correct order is obvious, and — the one that matters most —
a **cross-encoder symmetry probe**.

The symmetry probe is two requests: score `(A,B)`, then score `(B,A)`. A cross-encoder reads
an ordered prompt, so the two differ. A bi-encoder computes cosine between independently
encoded vectors, so they are *identical* — swapping arguments cannot change a dot product.
That means it detects the worst failure this model family has (a reranker silently served as
an embedding model — the bi-encoder catch-all `recipes/rerank/README.md` guards against) **with no
labelled data, no expected ranking, and no log parsing**. Mock-verified as non-redundant: the
symmetric mock passes the ranking check and the uniform checks and fails *only* symmetry,
which is exactly how the real bug presents. `--asymmetry-eps` sets the threshold (1e-4);
failure is fatal.

Read the score checks as a decision table rather than a scorecard: uniform **and** rank
failing together points at template/classifier wiring; rank passing while symmetry fails is
the bi-encoder; uniform failing while rank passes is a depth or temperature problem.

Latency at low `--requests` is an anecdote and the tool says so; compare medians of
repeated runs before believing a delta.

## plugins/pooling_bench_framework.py

The pooling lanes' `BenchmarkingPlugin`: it lives in the repo's top-level `plugins/`
directory (not `tools/`, which stays stdlib-only — this module imports `sparkrun` by
definition), it measures nothing itself, and it drives `tools/pooling-bench.py` from a
sparkrun **profile**, so a pooling sweep gets what every other lane gets from a framework —
one resumable artifact per cell (`000_embed_c1.json`), gap detection on a cell that measured
nothing, an exported `--output` measurement, and `sparkrun benchmark pooling …` as a
first-class subcommand.

**A registry cannot supply a plugin, and this repo cannot fix that.** sparkrun's plugin
discovery is config-driven and separate from the registry it clones: a `RegistryEntry` is
`subpath` / `tuning_subpath` / `benchmark_subpath` / `mods_subpath` / `format` and nothing
else (`sparkrun/core/registry.py:170-181`), so no registry field can point at a plugin
directory. Out-of-tree plugins arrive two ways — a `plugins.paths` directory
(`sparkrun/core/external_plugins.py`, every module inside is imported and each must declare
`SPARKRUN_PLUGIN_API_VERSION = 1`) or a distribution entry point in the `sparkrun.plugins`
group — and **both are user actions on the machine running `sparkrun`, not registry
content.** The clone therefore ships the modules and the docs ship the two lines; without
them the framework is simply not registered.

This clone ships both modules as one small distribution (`plugins/pyproject.toml`) with two
`sparkrun.plugins` entry points, installed **editable** into the tool that runs sparkrun, so
the sources stay in this clone where edits take effect without a reinstall:

```sh
uv pip install --python ~/.local/share/uv/tools/sparkrun/bin/python \
  --config-settings editable_mode=compat -e <path to this clone>/plugins
```
```yaml
# config.yaml
plugins:
  enabled:
    aneda_runtime: true
    pooling_bench_framework: true
```

`editable_mode=compat` is required. Setuptools' default editable install resolves the module
through an import hook, which sparkrun's `physical_origin` (`PathFinder`,
`core/managed_plugins.py:22-34`) cannot see; the row then reports
`Plugin API declaration unavailable`. Compat mode writes a plain `.pth`, so the module is
found on `sys.path` like an ordinary install. The `enabled` lines are required because an
installed entry-point integration is off by default (`core/plugin_policy.py` `plugin_state`
returns `source is not PluginSource.INSTALLED`).
`sparkrun plugins list` then shows both rows `installed  compatible`, and
`sparkrun benchmark pooling --help` exists (a framework's `categories` become subcommands).
Only the head that drives the sweep imports it — never the serving nodes: the scheduler runs
the instrument locally and hands it the endpoint URL.

**Why not `plugins.paths`.** A directory plugin has no distribution, so stock sparkrun has
no Python range to read and prints `Python compatibility unknown`. Release 0.4.3 reads
`requires_python` in only three places (`core/plugin_compatibility.py`): a distribution's
`Requires-Python` (bundled or `plugin.package`), a managed plugin's stored
`requires_python` (from its `pyproject.toml`), and the in-tree `sparkrun` distribution — a
sidecar key it is not. The `distribution` route above is the one that needs no plugin store
and no per-plugin repo. The row's Sparkrun range comes from the `dependencies` requirement,
the Python range from `requires-python = ">=3.12"`; `tests/test_plugin_package.py` guards
both. **The `a0` floor is load-bearing** — every build in use is a PEP 440 pre-release
(`0.4.2-alpha+g36d8a44`, `0.4.3-alpha+g561b14b`), and a pre-release is *outside* a plain
`>=0.4.2`, so a "tidier" floor flips the row to `incompatible`.

**Reinstall after every core update.** `sparkrun update` on a git channel always runs
`uv tool install <channel requirement> --force` (`cli/_self_update.py:122`), even when the
commit did not move; that recreates the tool environment and drops this install. Measured
2026-11-30: after `sparkrun update` the distribution and both rows were gone; re-running the
`uv pip install` line restored `installed  compatible`. Until it is re-run the plugins are
not registered at all — `aneda` recipes lose their runtime — so the install belongs in the
post-update step. A managed plugin survives updates, but it needs one git repo per plugin
with `plugin.toml`/`pyproject.toml` at its root and copies the payload into
`~/.config/sparkrun/plugins/`, which this single clone cannot supply (its root manifest plus
`[project] dependencies` would turn the checkout into a uv project).

**The repair is a command, not a reminder.** `tools/ensure-sparkrun-plugins.py` resolves the
tool venv from the `sparkrun` launcher's own shebang, reads the
`sparkrun-recipe-registry-plugins` dist-info in its site-packages, and re-runs the editable
install only when it is missing (`--check` reports without touching anything; exit 2 means the
environment could not be identified, naming what was looked for). The head's Aneda relaunch
scripts run it as a preflight **before** stopping the serve, so a routine `sparkrun update`
can no longer leave `runtime: aneda` arms unlaunchable. The deployment model is the editable
one above: plugin source edits take effect without a reinstall, and the distribution drops
only when `uv tool install --force` recreates the environment — a managed-plugin snapshot
would instead be copied into the plugin store and go stale on the next edit.

Profile contract — one task per `concurrency` value, and `kind` is **required** because
embed and rerank answer on different routes, so neither is a safe default:

```yaml
framework: pooling-bench
args:
  kind: embed                 # embed | rerank
  mode: embed-v1-chat         # instructed form; embed-v1-raw is the A/B, never a default
  concurrency: [1, 4, 8, 16, 32]
  requests: 100
  input_tokens: 256
  dimension_check: 4096       # 2048 for the 2B / 4096 for the 8B AWQ encoder
  salt: true
  warmup: 5
```

```sh
# the shipped ladder pair (benchmarking/pooling-ladder-embed.yaml / -rerank.yaml),
# on an arm that is already serving
sparkrun benchmark pooling recipes/embed/qwen3-vl-embedding-8b-awq-4bit-vllm-b12x.yaml \
  --hosts <node> --skip-run --profile benchmarking/pooling-ladder-embed.yaml --output ladder.yaml
```

**How the framework gets picked, and the one way to get this wrong.** `framework_name` and
`categories` are what register it: `sparkrun benchmark pooling …` exists because
`categories = ("pooling",)`, and `--framework pooling-bench` is the explicit alternative.
What matters is *when* it is chosen — a pinned category subcommand sets the framework from
its category **before** the profile is read (`sparkrun/api/_benchmark.py:496-515`), and the
profile's own `framework:` key only fills one that is still unset (`:553-554`). So either run
`benchmark pooling`, or run `benchmark run` with the profile naming the framework; run a
pooling profile under `benchmark performance` and llama-benchy gets pooling args (measured
2026-10-15: `Error: Benchmark incomplete`, exit 1, no number), while `--framework
pooling-bench` under `performance` is refused outright — `Error: Framework 'pooling-bench' is
not registered for category 'performance'`.

Every other arg is rendered straight onto the instrument's command line (`-b
docs_per_query=10` for the rerank kind), so a new pooling-bench option needs no edit here and
a misspelt one fails in the tool's own argparse. Two failure modes worth knowing: a missing
`kind` raises `BenchmarkError` from `build_task_list` *before* any launch (sparkrun prints it
as a traceback — the message is the last line), and a target that answers nothing fails the
task and aborts the run rather than exporting a number. Guard:
`tests/test_pooling_bench_framework.py` (command shape, the cell-identity keys compared
against a *real* instrument payload, and negative controls proving both "measured nothing"
and a mismatched cell are rejected).

## quality-battery.py

`sparkrun`'s benchmarking path measures **speed** only. A quantized checkpoint can
lose quality without losing a single token/s, so the DeepSeek-V4.1-Flash EXL3 work
needed a quality instrument and had none — the only published numbers were the
checkpoint author's own in-domain calibration rows. This is that instrument.

Two deterministic, exact-match tiers over `/v1/chat/completions`:

- **`easy` (19 tasks)** — arithmetic, word problems, simple logic, factual recall,
  formatting, code basics, one needle. Proves a server answers and is not
  degenerate. It **saturates** (a competent model scores 100 %), so its number
  **cannot rank quality**; do not quote it as one.
- **`hard` (18 tasks)** — multi-step arithmetic with a required intermediate,
  exact constraint-following (count, reverse, case, JSON-only), false-premise
  traps (feathers-vs-steel, bat-and-ball, machines-and-widgets), in-prompt recall
  with a distractor, and longer code comprehension. Built to fail, so a
  non-perfect score is the informative result.

Why it is not just `curl`: every failure that matters returns **200 with plausible
text**, so scoring is exact-match/regex, `temperature` is pinned to 0, prompts are
unique (no shared prefix, so a radix cache cannot flatter a run), and **every raw
reply is kept and printed**. Two ground-truth bugs in this file's own history
(a forgotten 10 % tax; `'sparkrun'[::-1]` mis-typed as `nurknaps`) were caught
*only* because the raw answers were visible — read the failures, do not just read
the score.

Determinism caveat: DeepSeek-V4.1 is documented as not bitwise-stable across
batch composition, so a task can differ run-to-run at `temperature 0`. Use
`--repeat N`; a task that flips is reported as `FLAKY` and should be treated as
unstable, not scored.

```sh
python3 tools/quality-battery.py http://<head>:8000 --tier both --repeat 3 --json q.json
```

**Keyed serves:** `--api-key-env NAME` reads the bearer key from that environment variable
(never from argv, never printed) and sends `Authorization` on the `/v1/models` probe and every
chat call; the flag absent sends no auth header, as every keyless lane did before. A named
variable that is unset or empty aborts naming it, and a serve that answers 401/403 is reported as
**the serve rejected the credential** with exit 2 — an auth failure is never scored as 0 %.

**Budget:** house runs take `--max-tokens 4096`. A thinking arm at 1024 can spend the whole
allowance reasoning and return a truncated answer (`finish_reason: length`) — `big-1` came back
`11111` instead of `1111111110` on Nemotron-3.5-Lightning that way. That is a **budget miss, not a
capability miss**: re-ask before recording a failure (4096 was the budget on 42 of the 43 house
receipts up to 2026-10-21).

**Mode is part of the number:** `--thinking on|off` sends
`chat_template_kwargs {"enable_thinking": bool}`, and **unset sends no kwargs at all**, so every
lane measured before 2026-10-22 sent the identical request bytes and its receipts stay comparable.
Say which mode a score came from: on `Spark-X2.6-4B` the same battery scores **37/37 thinking-on and
30/37 stable thinking-off** (decode rate is not the only thing a caller gives up).

Measured on `deepseek-v4.1-flash-exl3-tp4-vllm` (2026-09-24): easy 19/19, hard
17/18 = 94.4 %, stable over 3 repeats; the single hard failure is character
reversal of an uncommon word (`sparkrun`), which common and long words pass —
a checkpoint weakness, **not** a proven quantization defect (no release-checkpoint
comparator was run). Full write-up: `attic/ds4/AGENTS.md` §7.6.

Live consumer: `recipes/ds4/benchmarks/run_benchmarks.py` imports this file verbatim for the
house tier of the deepseek vs deepseek-turbo gateway comparison (`recipes/ds4/benchmarks/README.md`).

## build-dsv41-engram.py

Builds the DeepSeek-V4.1-Flash **Engram tables** from the *online* Hugging Face repo,
without downloading or unpacking the model weights into a local HF cache.

The TensorFold TP=2 lane (`recipes/ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml`)
serves from the EXL3 checkpoint, whose quantizer **omitted the Engram tables**. The tables
(189 GiB, layers 1 and 14) exist only in the *official* `deepseek-ai/DeepSeek-V4.1-Flash`
repo — a ~285 GB checkpoint. `huggingface_hub` snapshotting it to reach 189 GiB of tables
means materializing the whole model. This tool instead speaks **HTTP byte-range GETs** to
the HF CDN, reads the two shard headers to locate the four `engram.embed.{weight,scale}`
tensors, and copies their ranges into a small self-contained directory that the engine
reads verbatim.

```sh
# pre-warm a node for the TP=2 lane (the launcher's TF_DS_ENGRAM path)
python3 tools/build-dsv41-engram.py --out /cache/huggingface/hub/dsv41-engram --workers 24

# slow link: run it detached, then poll; it survives logouts and ssh drops
python3 tools/build-dsv41-engram.py --detach         # prints pid + log path
python3 tools/build-dsv41-engram.py --status         # progress; exit 0 = complete

# offline completeness check (no network); exit 0 = complete
python3 tools/build-dsv41-engram.py --check

# smoke test, no big transfer
python3 tools/build-dsv41-engram.py --layers 1 --limit-rows 5000 --out /tmp/engram-smoke

# knapcio TP=4 packed 264-B shards instead (parity with pack_engram.py)
python3 tools/build-dsv41-engram.py --format packed --tensor-parallel 4 --rank 0 --out /tmp/engram
```

Run it **on a node** (not through `sparkrun`) to pre-warm: with a bare `--out` it
writes the host HF cache the container bind-mounts
(`~/.cache/huggingface/hub/dsv41-engram`), resumable across interruptions. Run it
inside the serving image and it uses the in-container path. It always resumes: an
interrupted fetch continues from its `.engram-progress.json` cursor.

**Why ranged reads, not `hf_hub_download`.** A GB10 has ~117 GB of usable unified memory and
the source is 189 GiB; snapshotting or buffering it does not fit. The tool bounds each
in-flight range, writes straight to disk, and advises written pages `POSIX_FADV_DONTNEED`,
so **peak RSS measured ~0.6 GiB** while writing 94 GiB (verified on `[.34]`, 2026-10-06). One
ranged request per 256 MiB segment also keeps the request count low enough to avoid HF's
`429`; one request per chunk does not (observed at ~12k requests on a full table).

**Output layout.** `--format safetensors` (default) writes `engram-l<L>.safetensors`, one per
layer, each with that layer's `.engram.embed.weight` and `.engram.embed.scale` as two
contiguous planes. This is exactly what TensorFold's `Engram` reader expects: it globs
`*.safetensors` in `TF_DS_ENGRAM` and reads row `i` at
`8 + header_len + data_offsets[0] + i * prod(shape[1:])`. `--format packed` writes the
knapcio TP=4 layout (magic `DSV1EN41`, 4096-B header, 264-B records). Both are resumable.

**Wiring.** `recipes/cybersec/mods/dsv41-engram-fetch/` (unmounted mod) wraps this builder as a
pre-exec hook, but **no shipped recipe mounts it** as of 2026-10-17: both TP=2 arms read their
Engram tables from the combined `littlecedar/DeepSeek-V4.1-Flash-EXL3-2.9bpw-with-engram` pack,
which carries them in its own `engram/` subdir and which the launcher prefers (the ds4 arm serves
that pack directly; the cybersec abliterated arm grafts onto it and reaches the tables through the
launcher's `--stock-model`). The mod remains the **out-of-band pre-warm path** for a node without
the combined pack — and the engram path the open 1017 refresh item still names. Its invocation is
unchanged: **always fetches detached** — sparkrun runs a mod as a pre-exec hook under a hard
600 s timeout, and a slow-link fetch can take hours, so a blocking fetch is a
launch-killing risk (observed); it is a no-op once the tables are complete (`--check`), and
`--detach` prints a pid and log path to poll with `--status`. For a fresh deployment the honest
path is to
**pre-warm each node out-of-band** with this tool, or to declare an Engram repo in the
recipe's `distribution_config.models` so sparkrun downloads it once on the head and
rsyncs it to the workers (`--verify-rows N` re-fetches N random rows from the source
and compares them to the output). Guarded by `tests/test_dsv41_engram_builder.py`
(stdlib-only, network-free): the decisive check re-implements the reader's addressing
rule and proves the emitted bytes satisfy it.

## build-dsv41-combined.py

Vendors **one local Hugging Face repo** that carries everything the TensorFold TP=2
lane needs, so a node no longer stitches three sources together:

- `Mia-AiLab/DeepSeek-V4.1-Flash-EXL3-2.9bpw` — the EXL3 2.9 bpw weights (39 shards,
  ~196 GiB) and the EXL3 `config.json` / `quantization_config.json` (authoritative);
- `deepseek-ai/DeepSeek-V4.1-Flash` — the **updated prompt** (`chat_template.jinja`),
  `tokenizer.json` / `tokenizer_config.json`, and the whole repo under `upstream/`;
- the **Engram tables** (layers 1 & 14, ~189 GiB) that the EXL3 quantizer omitted,
  written to an `engram/` subdir.

```sh
# build the repo (~430 GiB free); stages shards 47/48 for a fast local rebuild
python3 tools/build-dsv41-combined.py --out ~/.cache/models/DeepSeek-V4.1-Flash-EXL3-2.9bpw-combined

# ranged-fetch the tables from HF instead of staging 203 GB of shards
python3 tools/build-dsv41-combined.py --out <dir> --engram-online
```

**Why a subdir for the tables.** The engine globs `*.safetensors` **non-recursively**
in its Engram dir; at the repo root that glob would also walk the 39 EXL3 shards. So
the tables live in `engram/`, and `mods/tensorfold-dsv41-launcher` prefers
`<model_dir>/engram/`, making `model: <this repo>` sufficient (consumed by
`recipes/ds4/deepseek-v4.1-flash-tensorfold-tp2-1m-sglang.yaml`).

**Why stage the shards by default.** A direct ranged read of the two tables runs at
~15 MiB/s (hundreds of small segment requests), while a whole-file `hf download` of
`model-00047/48` runs at ~170 MiB/s; the local rebuild then streams disk-to-disk.
`--engram-online` is there for the low-disk case.

Output includes `provenance/SOURCES.json` (pinned revisions) and `provenance/MANIFEST.json`
(per-file size + sha256), plus `provenance/chat_template.exl3.jinja` (the prompt the
EXL3 conversion shipped, kept for comparison) and `provenance/README.md` (the layout and
the distribution model). **Never reads tokenizer or chat-template content** — files are
moved and hashed as bytes only.

**Distributing.** `sparkrun` distributes models **by repo id into the node HF hub cache**
(`huggingface-cli download <id> --cache-dir <cache>/hub`); a local directory is not
auto-distributed. Push the repo to the org (`hf upload`) and point the recipe's `model:`
at that id, or pre-place `models--<org>--<name>/snapshots/<rev>` on each node.

Guarded by `tests/test_dsv41_engram_builder.py` (the launcher's combined-repo resolution)
and the recipe guards in `tests/test_ds4_recipes.py`.

## needle-haystack.py

`sparkrun`'s benchmarking path measures **speed**, and `quality-battery.py` plants
a single needle in a ~3k-word haystack — a reasoning probe, not a context-window
probe. It has since produced the DS4 lane's 1M receipts on our hardware (measured
below): the TP=4 canary passed at 985k, and the TensorFold TP=2 lane passed a 262k
sweep plus a ~959k probe on 2026-10-10.

It builds a haystack that reaches a requested context length, plants a needle at
each requested depth, asks for it, and reports where the window was actually
reached. The default depth grid is **every 10% of the window** (10…100), the
standard needle-in-a-haystack shape and the one the mod work cites
("needle correct at 799K", `attic/ds4/AGENTS.md` §7.5).

```sh
python3 tools/needle-haystack.py \
  --model deepseek-ai/DeepSeek-V4.1-Flash \
  --context-length 1000000 \
  --api-endpoint http://<head>:8000 \
  --json needle-1m.json

python3 tools/needle-haystack.py --selftest     # offline, no GPU, ~1 s
```

**`--json needle-1m.json`** writes the full result of the run to that file as
JSON — it is not a mode and it changes nothing about the test. The file is a
path you choose; the argument names a directory-relative destination, so
`needle-1m.json` means "write `needle-1m.json` in the current working directory".
The report the tool prints to stdout is a summary; the JSON is the durable
artifact and the thing to keep, because it carries what the summary drops:

- `model`, `endpoint`, `context_length`, and the server's `max_model_len`;
- the `calibration` block (the probe's measured tokens and the chars-per-token
  ratio actually used to size every prompt);
- one record per depth with `prompt_tokens` (the server's own count), `hits`/`of`,
  `latency_s`, `status`, `attempts`, and **the raw reply to every needle**, pass
  or fail — the replies are the reason it exists: summarised scores hide a wrong
  answer key, raw replies do not (`self-check-your-own-tools.md`);
- the final `verdict`.

Pick a filename that encodes the recipe or boot it measured (`needle-1m.json`,
`needle-knapcio-tp4.json`); the JSON records the *endpoint*, not the recipe name,
so the filename is the only place the recipe is written down. Omit `--json` and
the run is identical — you just lose the artifact and keep only the stdout
report.

**`--verbose`** prints live, **timestamped** progress to **stderr**, so you can
watch a run that otherwise sits silent for minutes on a deep prefill. Each line
starts with a local-time `[YYYY-MM-DD HH:MM:SS]` stamp (self-contained, no OS
locale), so a transcript can be correlated with the server log afterwards. It
narrates the endpoint and resolved model, the server's `max_model_len`, the
calibration outcome, the depth list, and then per depth an `attempt N … ~T tokens
to send` line before the request and a `PASS/FAIL/TRUNCATED (hits, prompt_tokens,
latency)` line after it. It is stdout-clean by design — the report and the
`--json` redirection stay parseable — so `python3 tools/needle-haystack.py …
--verbose > report.txt 2> progress.log` separates them, and `--json` on stdout is
never polluted by progress:

```
[2026-10-03 20:04:44] [nh] endpoint http://<head>:8000, model deepseek-ai/DeepSeek-V4.1-Flash
[2026-10-03 20:04:44] [nh] server max_model_len: 1048576
[2026-10-03 20:04:46] [nh] calibration: largest two probes agreed; sweep stopped early [~65536→75283tok; ~32768→37481tok]; using 4.0065 chars/token
[2026-10-03 20:04:46] [nh] depths: [100]  (1 prefill(s))
[2026-10-03 20:04:46] [nh] depth 100%: attempt 1, 4120189 chars, ~1027605 tokens to send (ratio 4.0065 chars/token)
[2026-10-03 20:10:59] [nh] depth 100%: PASS (1/1 needles, prompt_tokens 1026494, 373.22s)
```

As a library, pass `verbose=True` to `run_needle_test(...)` for the same stream.

**Why it is not just `curl` — a 200 OK proves nothing here.** A server that
silently truncates, was started with a smaller `max_model_len`, or answers from a
cached prefix all return 200 with plausible text. So the tool checks what the
status line cannot:

- the **actual** `usage.prompt_tokens` per request, and whether it reached the
  requested length — a prompt the server *accepts but reports as short* is a
  `TRUNCATED` finding, not a pass, because the run did not test the context it
  claims to;
- `temperature=0`, and a haystack that is **unique per depth** (a shared prefix
  would let this fleet's radix cache serve the deeper request from the shallower
  one and hide a real retrieval failure);
- the raw reply is kept and printed for every depth, pass or fail, so a scoring
  bug is visible rather than trusted.

**Sizing is measured, and capped to the served window.** Two things are
load-bearing, and the tool got both wrong in its first cut (`VERIFIED`
2026-10-03 against the live 1M endpoint):

- It reads the served window from `/v1/models` — `max_model_len`, or
  llama.cpp's `meta.n_ctx` (its entry carries no top-level window key) — and
  **never builds a prompt longer than the server advertises**, leaving a 2 %
  headroom. Filling exactly the window is not possible — a request for
  1,048,576 tokens always arrives a little over and is rejected — so the
  deepest depth serves ~1.03–1.07M tokens.
- It **measures** chars-per-token with a **size sweep** (`--chars-per-token N`
  overrides it). The naive ~4.6-char estimate overshoots this fleet's tokenizer
  by ~15 %; more subtly, *each probe size builds a different haystack*, so the
  measured ratio carries a content variance that shrinks with size (measured on
  this fleet against the 1M truth of 4.0139: ~0.65 % spread at 8k, ~0.31 % at
  65k, ~0.09 % at 128k). The sweep (`65536, 32768, 8192`) probes largest-first
  and takes the ratio from the **largest usable probe**, which reads within
  ~0.06 % of truth — a few hundred tokens at a 1M target, well inside the 2 %
  headroom. 128k was tried and dropped: its extra precision cannot change the
  outcome and costs ~15 s more prefill. Smaller sizes are fallbacks for
  narrow-window servers, and probe targets are kept well below the window (the
  build overshoots its target by ~15 %), so a probe is never a request that 400s.
- A depth that was **cut rather than answered** — empty content with
  `finish_reason: length` — is recorded `TRUNCATED` with the cut named
  (completion budget spent on reasoning vs window exhausted), never as a
  retrieval miss; the per-depth `finish_reason` is in the artifact.  The first
  llama-cpp arm hit this at the suite's 256-token needle default (a thinking
  template spent it inside the think block).

The first cut's failure mode was quiet until you watched the server logs: on a
too-long error it shrank the *chars-per-token ratio* and rebuilt an equally-long
prompt, so a 1M request kept arriving as ~892k tokens — still over the window —
while each rejected attempt paid a full multi-minute prefill. It looked like a
400 loop, not a wrong answer. The retry now shrinks the **token target**, and
when the engine's error body carries the counts (`The input (N tokens) is longer
than the model's context length (M tokens).`, or llama.cpp's `request (N tokens)
exceeds the available context size (M tokens), try increasing it` with
`"type": "exceed_context_size_error"` and the counts in `n_prompt_tokens` /
`n_ctx`) it parses them and corrects the ratio exactly instead of guessing.
Matching only the SGLang/vLLM wording is how the first llama-cpp arm's 131k
rung ended as a hard error instead of a retry, so the matcher and the counter
parser now cover both engines.

**Exit codes** distinguish *the server errored* from *the server answered
confidently and wrongly*, so a runbook can use it: `0` all depths retrieved and
reached the window; `1` transport / unreachable / every request errored; `2` bad
flags; `3` a check failed — a miss or a short (truncated) prompt.

**The tool carries its own negative controls.** `--selftest` runs the whole
ladder against an in-process mock with four controls — correct, always-wrong,
truncating, and an over-window 400 in llama.cpp's wording — and asserts each is
classified the way it must be. A guard that
has only ever passed is not a guard (`self-check-your-own-tools.md`), and the
same controls are re-run by `tests/test_needle_haystack.py`, which also
pins determinism across processes (the tool once seeded prompts with Python's
per-process-randomised `str` hash, which silently broke reproducibility).

Measured (`VERIFIED 2026-10-03`, `http://<head>:8000`,
`deepseek-ai/DeepSeek-V4.1-Flash`, TP=4 SGLang, one boot):

| window | depths run | result |
|---|---|---|
| 32k | 10 / 50 / 90% | 3/3 retrieved (prompt_tokens ~37.5k, pre-calibration) |
| 64k | 10 / 50 / 90% | 3/3 retrieved (single 8k probe, 4.037 chars/token, ~66.0k) |
| 1M | 100% | 1/1 retrieved (single 8k probe, prompt_tokens 1,006,665, 362 s) — *over target* |
| 1M | 100% | 1/1 retrieved (single-probe fix, prompt_tokens 1,034,340, 379 s) |
| **1M** | **100%** | **1/1 — sweep ratio 4.0173, prompt_tokens 1,029,226 (target 1,027,605, +0.16 %), 377 s** |

The 1M rows are the edge case that matters: 100 % depth is the deepest a prompt
can sit, and it is what exposed the overshoot. The sizing improved across the three
fixes — the single 8k probe predicted a 1,036,572-token prompt for a 1,027,605
target (+0.87 %, a rejection), the sweep predicts 1,020,107 (+0.16 % at the server,
comfortably inside `max_model_len`). A full 1M ladder (all ten depths) is ~10 cold
prefills of up to ~20 min each and is left to the operator; the tool exists so
that run is reproducible.

**2026-10-10, TensorFold TP=2 lane** (receipts in `recipes/ds4/README.md`): 262k sweep
3/3 at depths 10/50/90 % (prefill 190–364 s per probe) and a single ~959k probe at
depth 50 %: 1/1 at 958,919 prompt tokens, 1226.7 s prefill (~782 tok/s) — retrieval
intact at ~96 % of the 1M window.

## gate-37111.py

Nothing else in `tools/` **soaks**. `quality-battery.py` and `qwen4-quality-eval.py` score a
short answer once, `needle-haystack.py` retrieves once per depth, and `sparkrun`'s
benchmarking path measures speed — none of them sit on a server for an hour, compare a warm
prefix against a cold one, or watch for degeneration. Two upstream SGLang bugs corrupt
output **silently** on exactly the engine and topology the qwen4 lane ships
(Qwen3.8-Flash-Next, QSA sparse attention + NEXTN speculative decoding, GB10 / SM121, TP2):

- `sgl-project/sglang#37111` — "QSA + NEXTN decode graph silently corrupts output on GB10
  TP2" (opened 2026-08-30; open as of 2026-10-04);
- `sgl-project/sglang#38319` — "Chunked Prefill + Radix Insert race corrupts KV pages (QSA,
  Qwen3.8-Flash-Next)" (opened 2026-09-07; open as of 2026-10-04, proposed fix PR #38355
  open and unmerged).

Both return HTTP 200 with plausible-but-wrong text, so a health check, a throughput
benchmark and a `curl` smoke test all pass while the server emits garbage. The lane's rule
(the WORK doc's §14) is blunt: a config that is 10 % faster and occasionally emits garbage is
a regression. The issue states are kept in the tool's `UPSTREAM` block and printed at start
and into every report, so a verdict is self-describing instead of re-derived from memory.

```sh
# default soak: 1 minute, temperature 0, tool loop, no depth padding
python3 tools/gate-37111.py --base-url http://127.0.0.1:8000

# a real release gate: 90 minutes at ~100k depth, JSON artifact
python3 tools/gate-37111.py --base-url http://127.0.0.1:8000 \
    --depth-tokens 100000 --duration-min 90 --json gate-37111.json

# a fast smoke before a long soak
python3 tools/gate-37111.py --depth-tokens 8192 --turns 3

python3 tools/gate-37111.py --selftest     # offline, in-process mock, ~2 s
```

**`--thinking` off is explicit** (since 2026-10-19, `5eca6ba`): every request carries
`chat_template_kwargs.enable_thinking` as a boolean. It has to — the flag used to omit the kwarg, and a
thinking-by-default template (Qwen3.8-Flash-Next) then spent the whole essay budget inside the think
block and returned `content: ""` with `finish_reason: length`, which the detectors report as
degeneration plus truncation. A thinking arm needs `--thinking` *and* a larger `--essay-max-tokens`
(2048 is not enough here; 8192 was not either); a non-thinking arm is unaffected.

**Three failure modes, three detectors.** (1) *Repetition / `!!!!` collapse*, the signature
both reports describe: a reply is flagged if it is empty, shorter than 40 chars, more than
30 % punctuation, contains a ≤20-char fragment repeated 6+ times, or — for replies of 40+
words — has under 15 % distinct words. (2) *Truncation*, a reply the engine calls finished
that stops dead: `finish_reason == "length"` without a terminal character, or long prose
ending mid-clause on a bare alphanumeric. (3) *Prefix-cache corruption*, the discriminator
that makes this tool more than a vibes check.

**The discriminator is warm-prefix vs cold-prefix disagreement.** #38319's mechanism is a
radix node referencing KV pages a retract already freed, so its observable is
*prefix-specific and persistent*: every request sharing the corrupted prefix reads the same
garbage. The tool therefore asks a fixed canary (`47*89`, answer `4183`) twice — once at the
end of the soak with the long shared system prompt resident in the radix tree, once after a
cold re-ask (a `/flush_cache` POST, then GET if the method is gated, else a salted fresh
system prompt using `--seed`). `temperature=0` everywhere, so agreement is a pass and any
disagreement is corruption, not sampling noise; the report records which `cold_method` was
used. A canary that answers wrongly on *both* asks is its own finding.

The soak itself: every request carries the same long system prompt (`--depth-tokens N` pads
it toward N estimated tokens with a structured fake-registry ledger, so the prefix is
realistic rather than one repeated line; 0 = unpadded, otherwise the flag must be `>= 1024`
or the tool exits 2). Two of every three iterations are a deterministic tool-call turn
(`get_shard_status` / `verify_checksum` / `list_entries` with fixed args, accepted as either
native `tool_calls` or a JSON reply), the third is a non-looping ~600-word essay probe
(`--essay-max-tokens`, default 2048). The conversation grows across turns so prefix reuse is
genuinely exercised. Note `--chars-per-token` (default 4.0) only *builds* the prompt — the
report carries the server's real `usage.prompt_tokens`. `--model` defaults to the first id
from `/v1/models`; `--verbose` prints timestamped progress on stderr so a 90-minute soak
shows life while stdout and the `--json` artifact stay clean.

**Exit codes** separate *the server errored* from *the server answered confidently and
wrongly*, so a release runbook can gate on them: `0` PASS; `1` transport failure /
unreachable / every request errored; `2` bad flags (a non-positive `--duration-min` with no
`--turns`, or `--depth-tokens` between 1 and 1023); `3` FAIL. `3` also covers `PARTIAL` — a
run where no corruption was seen but transport errors kept it from completing — because a
gate must not turn an incomplete soak into a pass.

**A PASS is a negative result, not proof of absence.** #37111 has not had its cross-boot
frequency measured and #38319 is stochastic and appears at specific context sizes; the
default 1-minute soak is a smoke, not a release gate (§14 asks for 1–2 h at ~100k depth). A
report is only about the endpoint it records, and if `/flush_cache` is unavailable the cold
path falls back to a salt the server may decline. A FAIL, by contrast, is actionable on its
own. The tool says all of this at the end of a clean run and points at
`tools/gate-37111-design.md`, which holds the failure mode, the R0–R6 toggle ladder that
localises a FAIL to a named cause (radix off, the in-tree chunked-insert fix, eager vs
decode graph, spec off, chunk shape), and the "what a PASS proves" limits. Guarded by its own
`--selftest` (five mock behaviours — clean must PASS/0; degenerate, truncate, and both
radix shapes must FAIL/3, with the clean case asserted to produce no findings at all); no
`tests/` guard references it.

Lane state: `attic/qwen4/AGENTS.md` (the W4 row); run record and reproducer shapes:
`attic/qwen4/status/W4-GATE-STATUS.md`.

## qwen4-quality-eval.py

`recipes/qwen4/` now ships a single checkpoint, the locally-quantised
`local-inference-lab/Qwen3.8-Flash-Next-NVFP4` (the "labquant" export); the
`RadixArk/Qwen3.8-Flash-Next-NVFP4` reference arm was archived to `attic/qwen4/arms/` on
2026-10-14 (the instrument still runs against either). Labquant quantises
attention/GDN projections *and* the PLE n-gram table where RadixArk leaves them BF16, and its
own recipe caveat says benchmark wins are **not** evidence of equal quality — the lane had no
eval. `quality-battery.py` is a small generic battery shared with the DS4 lane; this is the
labquant-specific instrument, built to separate the two checkpoints on the exact paths
labquant quantises.

It measures **exact-match task accuracy** at `temperature=0` over
`/v1/chat/completions`, on a fixed, version-controlled battery that the tool pins to a
`battery_sha256` printed in the header and stored in the JSON. 38 tasks in six categories:

- **`arith` (8)** — multi-step arithmetic whose regex demands the *required intermediate*
  value as well as the final one, so guessing the answer without doing the steps fails;
- **`instr` (8)** — exact instruction-following (reverse, upper-case, JSON-only, count,
  hyphenated words), most of them anchored with `$`;
- **`falsepremise` (6)** — traps whose correct move is to reject the premise (US independence
  from France, Einstein failing maths, Mercury "reclassified", a third Curie Nobel, the
  largest prime, a woman winning the 1896 marathon); scored with the added `reject` kind, an
  accept-marker list, so answering the question as asked fails;
- **`recall` (6)** — long in-prompt recall with a decoy code, filler generated per task from
  `--seed` so prompts are unique and share no long prefix (a radix cache cannot flatter a
  run);
- **`code` (8)** — short Python/JS comprehension;
- **`verbatim` (2)** — one-copy round-trip of an exact string, the closest exact-match probe
  of the n-gram / PLE path that speculative decoding leans on.

Scoring kinds `num` / `any` / `re` are reused from `quality-battery.py` so the two
instruments read alike (`quality-battery.py` itself is not modified). The raw
`message.content` is scored; if `content` is empty but `message.reasoning_content` came back
— the split-channel shape SGLang serves for this model — the reasoning text is scored
instead and the record is flagged `reply_used_reasoning_fallback`, so a budget-exhausted
answer is visible rather than silently a fail.

```sh
python3 tools/qwen4-quality-eval.py                       # http://127.0.0.1:8000
python3 tools/qwen4-quality-eval.py --base-url http://host:8000 \
    --model /cache/runtime/labq-patched --json q4-labquant.json --repeat 3
python3 tools/qwen4-quality-eval.py --selftest            # offline, no GPU
```

`--repeat N` repeats the whole battery; a task that flips is printed as `FLAKY` and belongs
in the report as "unstable", not as a score — the same determinism caveat as
`quality-battery.py` (a reasoning-capable server may not be bitwise-stable across batch
composition even at `temperature=0`). `--limit N` runs the first N tasks of battery order,
`--seed` (default `20261004`) seeds the generated recall prompts, `--max-tokens` (1024),
`--timeout` (600 s) and `--api-key` pass through, `--model` is resolved from `/v1/models`
when omitted, and `--fail-under PCT` turns the run into a release gate that exits 1 when the
total percentage is below PCT (0 disables). **Every raw reply is kept and printed**, with the
final line carrying the per-category tallies, `TOTAL x/y = z%`, `stable-pass n/tasks` and any
transport failures; `--json` writes the whole artifact (battery version + sha256, per-task
pass vectors, per-category summary, every record with its reply and reasoning-fallback flag).
Measured numbers belong next to the *other* arm: this is a **paired comparator, not an
absolute quality score**, and a 38-task exact-match battery cannot certify an export — it can
only fail to find a gross regression on the axes it covers. It does not measure reasoning
quality, safety, calibration, long-context retrieval (`needle-haystack.py`) or throughput.
Exit codes: `0` the battery ran (the score is the artifact), `1` no request completed — the
endpoint was unreachable for every task — or `--fail-under` was missed, `2` bad flags.
Guarded by its own `--selftest`
(ground truth — every task's sample must pass its own scorer — prompt uniqueness with no
shared prefix over 16 chars, category coverage, `score()` units, and correct/wrong/empty
mock controls); no `tests/` guard references it.

Measured numbers live next to the arms: `attic/qwen4/AGENTS.md` (the W3 row) and
`attic/qwen4/status/W3-QUALITY-EVAL-STATUS.md` (the paired-run record).

## jev-decision-bench.py

The decision lane's scoring instrument for `autotrust/JEV-9B`. `sparkrun`'s
built-in `tool-eval-bench` path drives `/v1/systemone` (clef's surface); JEV
does not have one — its card's native System 1 contract is one
`/v1/completions` request per question with `logprobs` +
`allowed_token_ids` over the `jev-decision` LoRA, scored client-side with the
decision-head bias and per-kind calibration temperature. This tool speaks
exactly that contract (the request body and the `z_i = (lp + bias) / T`
softmax are the card's, verbatim) over the vendored Typed Decisions test
split — the same 400 cases / 2000 decisions tool-eval-bench v2.8.0 scores, so
the headline number is comparable with clef-flash's 70.3%.

Metric semantics mirror tool-eval-bench's decision plugin exactly (argmax
with first-listed tie-break, KL(gold ‖ pred) in nats with a 1e-12 floor over
the gold keys, Brier over the union, top-label ECE in 10 bins, the ★
rating at the 47.0% prior / 73.5% teacher-ceiling anchors). Documented
differences: one request per question (JEV's native per-question contract;
TEB sends all five questions of a case in one `/v1/systemone` request — same
decisions, different request shape, so latencies are not comparable), and
structured states serialize as sorted-key compact JSON (the vendor's
SystemOne convention; the JEV card documents only string states).

```sh
python3 tools/jev-decision-bench.py --base-url http://<node>:8000 \
    --cases <vendored>/test.jsonl.gz --json jev-decision-bench.json
python3 tools/jev-decision-bench.py --selftest     # offline, no network, ~1 s
```

The case file is the tool-eval-bench v2.8.0 vendored copy; the tool verifies
its decompressed sha256 against the vendored manifest and fails closed on a
modified split. Exit codes: `0` run completed (the score is the artifact),
`1` every request failed, `2` bad flags or case-file integrity failure.
Guarded by its own `--selftest` (golden prompt rendering, hand-computed
bias/temperature softmax, hand-computed accuracy/KL/Brier/ECE including a
tie case and a floor case); no `tests/` guard references it.

Measured (2026-10-12, `recipes/decision/README.md`): the card's worked choice
example reproduces (0.328 / 0.144 / 0.528 / 0.001 against the card's ≈ 0.33 /
0.14 / 0.53 / 0.001).


## decision-tandem.py

Answers whether co-serving a GPU decision model with a CPU one lifts accuracy, and whether
the two contend. Input is the `### Full Trace` section of a tool-eval-bench v2.8.0
`--decision-bench-only` markdown report (its durable artifact): the tool parses the
per-question predicted and gold distributions, then pools them question-by-question under two
equal-weight rules — **linear** (arithmetic mean) and **loglinear** (geometric mean /
product-of-experts) — and scores `argmax(pooled) == gold label`. It reports each model alone,
each ensemble, the exact two-sided McNemar test of the ensemble-vs-A accuracy delta, and a
per-kind table.

```sh
python3 tools/decision-tandem.py <a-report.md> <b-report.md> --a-name clef --b-name kai
python3 tools/decision-tandem.py --selftest     # offline, synthetic fixture, ~0 s
```

Both arms must speak `/v1/systemone` so the distributions share an option space: clef-flash,
Kai-0.6B, and Sol-2B do; JEV-9B does not (its card contract is `/v1/completions`, one request
per question, `tools/jev-decision-bench.py`) and its report is not accepted. The 2026-10-13
probe (result, pairing study, co-serve contention) is archived in
`attic/decision/AGENTS.md` §"CPU+GPU tandem probe (2026-10-13)"; the tool is re-run with
`recipes/decision/README.md` §"The clef + Kai ensemble", receipts
`~/benchmarks/decision-tandem-20261013/` and `~/benchmarks/decision-ensemble-20261015/`.

## decision-ensemble.py

The reference implementation of the clef + Kai ensemble, **served** as one
`/v1/systemone` endpoint. The ensemble is a client-side pooling rule, so every
re-implementation is a chance to get the rule subtly wrong (mean-then-argmax vs
argmax-then-vote, a different tie-break, a dropped label, a log-linear pool that
is scored as accuracy): this proxy imports `decision-tandem.py`'s `linear` /
`normalise` / `argmax` so the served ensemble and the analysed ensemble cannot
drift apart, and it answers the same wire shape both members answer. It fans a
request out to both members in parallel, pools each question by type
(`probabilities` for choice/score, the `noul` scalar for noul), and reports
`usage.input_tokens` as the **sum** of the two members' usage - the ensemble's
real compute bill. Both members must answer: a dead member is a 502 (and a 503
from `/health`), never a silent pass-through of the survivor.

```sh
python3 tools/decision-ensemble.py --a http://<node>:8020 --b http://<node>:8000 \
    --a-model Cloudflare/clef-flash --b-model vllm-sr/Decision-2.0-Kai-0.6B --port 8021
python3 tools/decision-ensemble.py --selftest     # offline, stub members, ~1 s
```

Two behaviours are load-bearing and both are asserted by `--selftest`:

* **One advertised model.** `/v1/models` returns the proxy's own id (`--as-model`, default
  `decision-ensemble`) and nothing else. Merging the members' ids looks tidy and is a trap: a
  client that auto-detects the model then sees two candidates and prompts for a number — with
  no TTY, tool-eval-bench v2.8.0 looped on `Select model [1-2]:` and wrote 3.7 GB of prompts
  into a log before the run was killed (2026-10-15). The client's model string is irrelevant
  here anyway: `--a-model` / `--b-model` decide what each member is asked for.
* **Per-request fan-out.** Each client request gets its own pair of threads; a shared small
  pool would make the proxy the ensemble's concurrency ceiling. `--selftest` asserts four
  concurrent clients overlap.

Measured 2026-10-15 (`.34`, both members booted from their recipes): pooling the two members'
own reports with `decision-tandem.py` gives **71.6% (1432/2000)** on the Typed Decisions test
split — +63/−37 against clef alone, exact McNemar p = 0.012 — and the recorded instrument pass
*through this proxy* (`uvx tool-eval-bench@2.8.0 --base-url http://127.0.0.1:8021 --model
decision-ensemble --decision-bench-only`, full 400 cases) scores **71.7% (1433/2000)** on the
same boot. Recomputing the served report's distributions with `decision-tandem.py` gives 1432:
the difference is one *exact tie* (`security_incidents_000055` severity, 0.28/0.28) where
tool-eval-bench breaks by first-listed option and `decision-tandem.py` by greater label —
served and offline agree on the argmax label at 1999/2000 and on the distributions to ≤5e-4,
so this is a tie-break convention, not a pooling difference. Read the *rate* as the pool's,
never as a member's: a pooled request costs `max(member)` latency, so the served ensemble runs
at the CPU arm's pace (**0.192 req/s, p50 5.2 s** on a 20-case prefix at c1; the full pass ran
p50 8.4 s co-resident) while clef alone serves 4.9 req/s. Receipts:
`~/benchmarks/decision-ensemble-20261015/` (`ensemble.json`, `reports/ensemble-served-c1.md`,
`logs/proxy-teb-r2.log`, `logs/proxy-correctness.log`, `ladder-ensemble-c1.json`).

## decision-ladder.py

The concurrent harness the decision lane's `C1`/`C2`/`C5`/`C10` columns need.
`sparkrun`'s benchmarking frameworks both drive `/chat/completions`, which no
arm in this lane serves, so the lane's throughput numbers can only come from a
tool that speaks the lane's own APIs; and the instrument that produces the
lane's accuracy (`tool-eval-bench --decision-bench-only`) is serial unless it is
given `--parallel N`. This tool replays the *vendored* Typed Decisions test
split - the same 400 cases the instrument scores, extracted from
`tool-eval-bench`'s own `vendor/typed_decisions/test.jsonl.gz` and verified
against its manifest sha256 - at a fixed concurrency per level and reports
**requests/s**, aggregate **decisions/s**, the per-request decisions/s at that
cell's median latency, TTFT p50/p95 and the decisions returned against the
decisions asked for. One `/v1/systemone` request is one case (five decisions in
one forward pass); `--api completions` swaps to JEV-9B's card contract, one
question per request (one decision), reusing `jev-decision-bench.py`'s body and
prompt rendering, so the JEV path cannot drift from the scoring tool.

Read the unit strictly: `req/s` here is **not** `t/s`, and a prefill-only scorer
has no decode rate to report, so these numbers never fill a `t/s` column. It is
a closed-loop rate (offer N, count completions) and the concurrency is the
client's, so quote the level with every number.

**A cell is verified, never merely timed.** A 4xx, a transport failure, an
unparseable body, a body truncated short of its `Content-Length`, a response
with fewer decisions than the case has questions, or zero decisions marks the
cell `ok: false`, prints `FAILED` with its error counts, and exits 1 - the rate
over the survivors is not the endpoint's rate.

```sh
python3 tools/decision-ladder.py --base-url http://<node>:8020 \
    --model Cloudflare/clef-flash \
    --cases <vendored test split>.jsonl --concurrency 1,2,5,10 --runs 5 --json ladder.json
python3 tools/decision-ladder.py --base-url http://<node>:8000 --api completions \
    --decision-head <jev decision_head.json> --model autotrust/JEV-9B \
    --cases <vendored test split>.jsonl --json jev-ladder.json
python3 tools/decision-ladder.py --selftest    # offline, stub server, ~2 s
```

Both lane servers **require** the request's `model` field (clef's `/v1/systemone` answers
`422 {"loc":["body","model"]}` without it), and `--model` is checked before any request is
sent rather than left to the server. `--runs` defaults to 5 (the registry's five-run
convention, pooled into one rate); the 2026-10-15 ladders below were single passes (`--runs 1`).

`--limit` takes a deterministic *prefix*, which samples one workflow of the
four; for a CPU arm that cannot afford 4 x 400 requests, slice with a stride
file instead (every 4th case keeps all four workflows at 1/4 the cost) and use
the same file for every arm being compared.

Guarded by `tests/test_decision_ladder.py` (31 tests): independent stub servers over
sockets cover the happy cell, `--runs`, both APIs, the artifact and exit codes, every failure
mode, and a `NegativeControls` ladder that re-derives the wire-counted decisions, the measured
wall, the per-request TTFT and the saturation ratio.

Measured 2026-10-15 (`.34`, each arm booted solo, `req/s` at c1/2/5/10):

| arm | c1 | c2 | c5 | c10 | p50 at c1 -> c10 |
|---|---:|---:|---:|---:|---|
| clef-flash (GPU), stride-4 slice | 4.89 | 5.11 | 5.16 | 5.51 | 206 ms -> 1.82 s |
| Kai-0.6B (CPU), stride-4 slice | 0.187 | 0.186 | 0.156 | 0.128 | 5.70 s -> 82.1 s |

Both arms are serial — clef buys 13% of throughput for 8.8x the latency, Kai
*loses* 32% for 14x — and the instrument's own `--parallel N` reproduces clef's
row within 1%, so this is the endpoint, not the harness. Numbers, unit
discipline and the index consequence: `recipes/decision/README.md` §"A req/s
ladder, not a t/s ladder" (receipts `~/benchmarks/decision-ensemble-20261015/`,
`ladder-*.json`).

## synthetic_png.py

Not a CLI — the one **library** in this directory, and the reason `pooling-bench.py` can
benchmark image-bearing score traffic honestly. vLLM's multimodal cache is keyed on image
*content*, not on URL: appending a random query parameter to every image URL left a run at an
identical 81.5 % prefix-cache hit rate and moved `mm_cache_hits_total` from 448 to 898 — all
450 new requests hit the cache despite 450 distinct URLs. So the only way to send genuinely
distinct pixels is to generate them.

Solid-colour PNGs are the cheapest way to do that: a flat image compresses to a few hundred
bytes, so 400 distinct images cost less bandwidth than one photographic one while still
presenting the vision encoder with the same patch grid — encoder cost follows sequence length,
not image entropy, which makes it a fair proxy for encoder and prefill cost. It is **not** a
proxy for realistic attention over real content and a flat image may be scored oddly: it
measures capacity, not quality.

Stdlib only (`base64`, `zlib`, `struct`). `solid_png_b64(width, height, rgb)` returns a
base64 non-interlaced 8-bit RGB PNG (colour type 2, every row filter byte 0 so zlib collapses
the image to a handful of bytes) and rejects out-of-range dimensions or channels with
`ValueError`; `solid_data_url(...)` wraps it as a `data:image/png;base64,…` URL;
`iter_chunks(png)` yields `(tag, data)` per chunk and raises `ValueError` on structural
damage (bad signature, truncated chunk, CRC mismatch, no `IEND`) — used by the self-check
rather than hand-computed offsets, which is exactly the kind of arithmetic a self-check
should not get wrong.

**Where it is imported from.** `tools/pooling-bench.py` loads it by sibling path in
`_synthetic_png_module()` (`importlib.util.spec_from_file_location("synthetic_png",
Path(__file__).resolve().parent / "synthetic_png.py")`) — by path rather than by name
because that file runs three ways (as a script, by path from a recipe, and via importlib from
tests), and pooling-bench exits with a message if the module is missing. It is consumed by
pooling-bench's `--synthetic-images` (one distinct PNG per document; implied `--multimodal
image`) at `--synthetic-size` WxH (default 480x640). `tests/test_qwen3_vl_embeddings.py` also
loads it by path to check that the same nonce gives the same image, different nonces give
different images, and that a corrupted PNG is rejected.

```sh
python3 tools/synthetic_png.py     # self-check, offline, stdlib only
```

The self-check decodes its own output using nothing but the standard library — header fields,
per-row `filter=None`, an all-flat-red pixel scan — confirms distinct colours produce distinct
bytes, and corrupts one byte to prove `iter_chunks`' CRC check actually fires (a negative
control, not decoration).

## bfcl-eval.py

`sparkrun`'s benchmarking path measures **speed**, and the repo's quality instruments
(`quality-battery.py`, `qwen4-quality-eval.py`) are in-house exact-match batteries that no
published number is comparable to. The explore lane's brief is frontier reasoning + **tool-calling**
models, and three of its shortlist entries publish **BFCL** scores (`inclusionAI/Ling-3.0-flash`,
`Aleph-Alpha/Kolibri-1`, `meta-models/Muse-Glimmer-30B`) — so BFCL is the standard suite that lane
needs, and the one its research doc names (`attic/explore/EXPLORE-MODELS-RESEARCH.md` §4).

This tool runs the official BFCL v3 questions against an OpenAI-compatible `/v1/chat/completions`
and scores them with a **port of the official AST checker**
(`bfcl_eval/eval_checker/ast_eval/ast_checker.py`, ShishirPatil/gorilla, AGPL-3.0): function name,
required parameters present, no unexpected parameter, and value **plus type** matched against the
gold answer with BFCL's own case/punctuation standardization (`"April 1, 2024"` == `"april1 2024"`;
an integer is accepted for a `float` parameter, a float is not accepted for an `integer` one).

**One deliberate deviation.** Same questions, same gold, same scoring rule; the *request shape*
differs. The official harness prompts the model for a BFCL-dialect function call as text and parses
it; this tool sends the functions through the OpenAI `tools` parameter and reads the structured
`message.tool_calls` back (with a JSON-in-`content` fallback). That is how a vLLM/SGLang serve
exposes tools (`--tool-call-parser`) and how the already-adopted `tool-eval-bench` drives them, so
the score is comparable **in kind** with a published BFCL number — not identical to it: a template
or parser that drops the structured call reads as "no call", which is a real finding about that
serve rather than a scoring bug.

Scored: `simple`, `multiple`, `parallel`, `parallel_multiple`, `irrelevance`, and their `live_*`
twins (plus `live_relevance`; `irrelevance` passes iff the model emits **no** call, `relevance` iff
it emits one). Not scored, by construction: `java`/`javascript` (language-specific type
converters), `rest`/`sql`/`exec_*` (executable, not AST, evaluation), and `multi_turn_*` (stateful
tool execution) — a `--categories` naming one of those is a bad-flag exit, not a silent skip.

The data is the official v3 JSON, revision-pinned (Apache-2.0). Fetch it once on the head node:

```sh
hf download gorilla-llm/Berkeley-Function-Calling-Leaderboard \
    --repo-type dataset --revision 61fc0608cfd831fcfbbaa676ebdfef0ed963eeda \
    --local-dir ~/bfcl
```

```sh
python3 tools/bfcl-eval.py --base-url http://127.0.0.1:8000 \
    --data-dir ~/bfcl --categories simple,multiple,parallel,irrelevance \
    --json bfcl.json
python3 tools/bfcl-eval.py --selftest     # offline, in-process mock, ~1 s
```

`temperature` is 0, and the raw `tool_calls` of **every** question — pass or fail — go into
`--json`, so a scoring mistake is auditable rather than trusted. **`--max-tokens` defaults to 512**,
which is the right default for a non-thinking arm and a truncation trap for a thinking one: a
reasoning template spends the budget inside the think block and the record then carries `calls: []`.
The artifact keeps the choice's `finish_reason` (since 2026-10-17; the two receipts written that
morning predate the field, so their `calls: []` rows cannot be re-diagnosed), which is what makes a
`length` cut distinguishable from a genuine no-call. The suite's `eval-suite.py --bfcl-max-tokens`
(default 4096) is the budget knob that matters for a sweep; check for it in the receipt's argv echo
before comparing two arms.
`--tool-choice` (default `auto`) is
there because on the explore lane's Ling arm auto mode answered in prose and only a forced
`tool_choice` produced structured calls: `auto` is the standard BFCL condition, `required` isolates
the parser. Exit codes: `0` the run completed (the score is the artifact), `1` no request completed
or `--fail-under` missed, `2` bad flags / missing or malformed data files. A transport error is
excluded from the score — never counted as a pass or a miss — and a question needing a modality this
tool does not send (an image) is skipped and counted, not scored.

**Verified.** `--selftest` runs five mock behaviours end-to-end (correct must score 100 %;
wrong-name, wrong-value, empty-output, and hallucinated-on-an-irrelevant-question must all be
rejected), and `tests/test_bfcl_eval.py` (47 tests) re-runs that ladder plus the negative controls it
does not isolate, drives the whole CLI over a socket against a mock endpoint, and pins the loader's
fail-closed rule. Offline against the real BFCL v3 AST split (2026-10-14), the ported checker accepts
a correct model's output on **1000/1000** questions — **400** simple, **200** multiple, **200**
parallel, **200** parallel-multiple — so the port agrees with the gold on every question a perfect
model should pass, and (from the guard and the selftest) rejects the tampered ones. One
official-split oddity worth knowing: `simple_363`'s question names the function
`restaurant_search.find_closest` while its answer key is `find_closest`; the checker scores by the
*description's* name, so a real model is unaffected, but a naive gold-replay keyed on the answer name
mis-scores it.

A score is not proof of quality: it is one instrument on one endpoint, and a reasoning-capable
server is not bitwise-stable across batch composition even at `temperature` 0.

## cache-audit.py

The one tool here that is not a lane instrument. `sparkrun`'s runtime cache
(`${WOPR_USER_CACHE}/sparkrun/runtime-cache/<family>/<model_key>`) holds every lane's compiled and
autotuned artifacts — ~2.5 TiB across the six nodes, in ~99 trees — and **the only way to tell a live
tree from a superseded one is the leaf key**, which sparkrun derives as
`sanitize(model)[:48] + "-" + sha256("<model>@<model_revision>")[:8]`. Nothing on the node knows the
registry's shipped set, and the `modlogs/` heuristic in AGENTS.md fails exactly where it matters most:
measured 2026-10-15 on the ds4 lane, the live tree (the recipe's current pin) and the superseded one
(the same model with an *empty* `model_revision`) carry the same `dsv41-sglang-overlay.log` and the
same mod set. This tool recomputes the key for every recipe and answers the question mechanically.

```sh
# the other half of the census is per node: `hf cache ls`, `df -h /home`
sparkrun setup prune-runtime-cache --hosts .30,.31,.32,.33,.34,.35 --all --dry-run > census.txt
uv run python -B tools/cache-audit.py --census census.txt --budget-gb 500
uv run python -B tools/cache-audit.py --selftest        # offline, no cluster, ~0 s
```

It accepts both census shapes — sparkrun's `would-remove <size> <host>:<path>` receipt and a
`du -sk`/`stat` listing under a `##### <host>` header — merges a tree seen in both (the dry-run rounds
sizes to 0.1 GB and carries no marker, so a first-wins parser would report every tree as unmarked and
pin its age at unknown), and labels each leaf `live` (a shipped recipe produces the key), `retired`
(only an `attic/` arm does) or `STALE` (nothing does). It prints per-node totals against the budget,
exits 1 when a node is over it, and prints the reclaim list with sizes, marker ages and the guarded
sweep command. **It deletes nothing and never calls a tree stale on recency** — the 72 h in-use rule
is applied on top of the key verdict, and an unmarked tree is reported as invisible to both of
sparkrun's sweeps rather than as free space.

`--selftest` pins the key derivation against six leaves read off the fleet (including the 48-char
label-cap case `…-AEON-ULTIMATE-UNCENSO-b9f737e7`, so a reader who "fixes" the truncation fails it),
the recipe scan finding the shipped keys and *not* producing the two stale ds4 keys, both parser
shapes, the merge rule, and the 72 h gate; `tests/test_cache_audit.py` re-runs that ladder inside the
repo's gate. Policy, budget derivation, and the reclaim list live in
`mad-science/STORAGE-POLICY.md`.

**The HF cache gets a pool verdict, not a node one.** Every node reports the same HF-cache usage
through the shared hub, so a per-node cap cannot be measured at all — the policy restates that rule at
pool level (2026-11-09). `--pool-usage-gb` plus `--pool-capacity-gb` prints the pool's usage, the cap
(90 % of capacity) and one PASS/OVER line, and exits 1 when over; either number absent is an error
rather than a default, because a guessed capacity would read as measured. It runs without a census:

```sh
uv run python -B tools/cache-audit.py --pool-usage-gb 13400 --pool-capacity-gb 24786
```

## refresh-sweep.py

`sparkrun` records pins in six places and nothing reads them back: the recipe's `model:` +
`model_revision:`, its `container:` digest, the mod/launcher revision constants
(`DEFAULT_REVISION`, `OVERLAY_REVISION`, `MODEL_REVISION`, `hf download … --revision`), the
Dockerfile's `ARG BASE_IMAGE` / `FROM …@sha256:` / `ARG <NAME>_REF`, and the engine ref inside a
fork-built image. Two hand surveys on 2026-10-22 found all of the failure modes at once — model
revisions behind Hub heads across five arms, a floating `ARG BASE_IMAGE` that made a rebuild
non-reproducible, and every llama.cpp arm frozen behind a publisher that stopped — so the survey is
a command now, and CI runs it.

```sh
uv run python -B tools/refresh-sweep.py --json /tmp/sweep.json --markdown /tmp/sweep.md --exit-code
tools/refresh-sweep.py --lane explore --only container-newer-release --exit-code   # one lane, one class
tools/refresh-sweep.py --recipe recipes/explore/kolibri-1-apex-24bpw-llamacpp.yaml
tools/refresh-sweep.py --cache ~/.cache/refresh-sweep.json --apply               # containers only
tools/refresh-sweep.py --accept-file tools/refresh-sweep-accepted.json --exit-code
```

**What it answers.** Per pin, a class from a fixed vocabulary — `model-current`,
`model-stale-weights`, `model-stale-docs`, `model-unpinned`, `model-unresolvable`,
`container-current`, `container-newer-release`, `container-floating`,
`container-tag-retired`, `container-unresolvable`, `build-input-current`, `build-input-newer-release`,
`build-input-floating`, `build-input-stale`, `build-input-unresolvable`, and
`stale-acceptance` — printed verbatim in the table, the JSON and the markdown so an issue
body can be assembled from it. Stale models are split **weights** vs **docs** by the unified diff
of `…/compare/{pin}..main`: a changed `.safetensors`/`.gguf` is a re-boot, a changed `README.md` or
`.eval_results/` is not. A repo id keeps its owner's spelling (`Qwen/…`, `inclusionAI/…`) — Hub
lookups are case-sensitive and are never lower-cased before a request.

**A digest pin is a freeze, and the two kinds of pin are read differently.** In a recipe,
`container: tag@sha256:…` whose tag moved is `container-newer-release`, because that is the line CI is
asked to bump. In a Dockerfile, `FROM tag@sha256:…` (or `ARG BASE_IMAGE`) is the reproducible form the
repo writes on purpose, so the same tag resolving elsewhere is `build-input-current` with the live
digest recorded — `build-input-stale` is reserved for a git build ref (`ARG <NAME>_REF`) that its
branch has moved past, `build-input-floating` for a tag with no digest (the actual reproducibility
defect), and `build-input-newer-release` for a tag the registry no longer publishes (report-only,
never applied).

**A tag with no digest is resolved, not assumed.** `container: repo:tag` is still
`container-floating` — the tie-break a re-push destroys, never auto-resolved — but only after its
registry is asked: the tag resolving through the manifest API keeps the class and records the digest
in `observed`; a tag the registry answers **404** for is `container-unresolvable`, because no fresh
node can pull it, so it gates like any other broken pin. A Dockerfile `FROM tag` (or `ARG
BASE_IMAGE`) with no digest is asked the same question and answered the same way: the tag resolving
keeps `build-input-floating` with the digest in `observed`, a **404** is `build-input-unresolvable`
(exit 2), and an unreachable registry leaves it floating with "tag existence unverified". A `FROM`
that names no tag at all has nothing to ask and stays floating. A registry that cannot answer
(timeout, 5xx, token failure) is *not* evidence of a missing tag: that pin stays floating with
"tag existence unverified" and the fetch error in the reason, so a wifi blip cannot escalate the run
to exit 2. Only Docker Hub and ghcr have an adapter; any other host stays floating-unverified. Every
shipped pin carries a digest (83 refs, 2026-11-03), so the nightly run makes no extra calls; the
number of lookups tracks the number of tag-only pins.

**Fail closed.** A pin the tool could not check is `*-unresolvable`, never silent cleanliness: an
unparseable recipe is an error, an empty selection is an error, an empty diff behind a moved head is
an error (the state is contradictory, so nothing is claimed), and a registry 404 on **both** the
pinned tag and its digest is `container-unresolvable`. The tag 404 alone is not enough, because a
digest-pinned ref pulls by digest: `repo:tag@sha256:…` is first resolved through the Hub's tag
listing, and when that tag has been retired (a rotated `nightly-…`, a deleted release tag) the pin is
re-checked against the registry's manifest API by digest — a surviving digest classifies
**`container-tag-retired`**, a missing one fails closed. That class is drift, not cleanliness: the
arm still pulls, but the tag a reader sees in the recipe no longer exists upstream, so the lane should
re-pin to a live tag when it next moves. Measured 2026-11-02: two media OMNI arms pinned
`vllm/vllm-omni:nightly-15bce345…@sha256:f3473cb3…`; the tag had been retired upstream (Hub API and
registry tag lookup both 404) while the digest — an **index** digest, hence the OCI image-index and
manifest-list media types in the `Accept` list — still served, and the sweep's tag-only reading had
escalated the whole nightly run to exit 2. Exit codes, which CI depends on: **0** no drift class
present, **1** drift present, **2** the sweep could not run (network, parse, git).
`--only` narrows both the report and the gate to the classes named, so a container-only job cannot be
failed by model drift; an exit of 2 is *always* 2, with or without `--exit-code`, so a broken sweep
can never read as clean.

**`--apply` is container-only by policy.** It rewrites `container:` lines whose class is
`container-newer-release` — the same tag resolving to a newer digest, which is a rebuild of the tag
the arm already names — and nothing else. It refuses to run on a non-empty `git status --porcelain`
(so a bump can never be folded into someone else's in-flight edit), refuses if the `container:` line
no longer matches the ref it surveyed, and prints per edited arm the boot command and the receipt the
bump needs (TTR to port-open, `/v1/models`, one smoke completion, then the arm's own ladder/battery).
**A model re-pin is never applied**: those are boot-gated by lane policy, and a newer tag the arm does
not already name is reported (`newest_tag`) for a human to choose, never auto-selected.

**Sources and caching.** Docker Hub tag listings and tag details, ghcr's anonymous pull token plus
the manifest digest, Hugging Face model metadata + raw compare diffs + commit lists (token from
`--token-env`/`HF_TOKEN`, else `~/.cache/huggingface/token`), and the GitHub API for llama.cpp and its
forks (`GITHUB_TOKEN`/`GH_TOKEN`, else the gh CLI's stored oauth token — unauthenticated GitHub is
60 requests/hour and the llama section needs about a dozen). `--cache PATH` stores responses with
their `cached_at`, and the report prints it beside any row served from cache; an entry older than an
hour is refetched, so a stale cache is never presented as current.

**The llama.cpp section is why the tool exists.** Every llama.cpp arm here runs a fork or a
third-party build: `brywil/llama.cpp@68fa28b` (`kolibri1`), `Xunzhuo/llama.cpp@c9f5974`
(`decision2`), and `scitrera/dgx-spark-llama-cpp:b10549-cu131` whose publisher stopped. The section
reports our refs with `behind_by` against **upstream** `ggml-org/llama.cpp` master (cross-repo
compare, same fork network) *and* against the branch that holds the ref, upstream head + date + latest
release, the `upstream_supports` map for the three features that motivated the forks (`graph_mtp` in
`src/models/mellum.cpp`, `src/models/kolibri1.cpp`, `src/models/vllm-decision2.cpp`) plus `121a-real`
in `ggml/src/ggml-cuda/CMakeLists.txt` — determined by fetching those paths at the upstream head and
matching text, so a 404 is `false` and only a network failure is `unknown` — and each llama-cpp
image's publisher status (newest tag, newest upload date). That is the answer to "can a stock build
replace this fork image?".

**Deliberate holds are declared, not silenced.** `--accept-file PATH` (default
`tools/refresh-sweep-accepted.json` when it exists) takes
`{"accepted": [{"ref", "class", "reason", "since"}]}`, where `ref` is a regex matched against a row's
pinned ref or its path, so one entry can cover a group of arms. An accepted row is still printed and
still appears in the markdown under its own **Accepted** table, but it does not gate `--exit-code` and
`--apply` will not touch it. An entry that matches nothing is reported as `stale-acceptance` and
**gates**: a hold that was fixed silently must not linger. The shipped file holds what is correct
today — the `lmsysorg/sglang:dev-cu13` arms (digest-frozen per lane policy) and the three `explore`
arms whose ghcr packages are still `internal` (anonymous pull 401 until the owner flips visibility,
tracked by `ask-ghcr-visibility-gated-images`). When a package goes public its hold matches no row
and the run goes red as `stale-acceptance`: delete the entry.

Measured 2026-10-22 against the tracked tree: 52 recipes, **59 model pins, 52 container pins, 13
build inputs**, 0 unresolvable, 12 gating drift rows and 8 accepted holds, exit 1 — `lmsysorg/sglang:dev-cu13`
had moved under 5 arms and `python:3.12-slim` under 2 (the seven `--apply` candidates, all accepted
holds today), 9 arms were behind on docs only, 1 behind on weights (the Mellum `mtp/*` files, also
accepted), 10 Dockerfile base images were digest-frozen and current, 2 `ARG <NAME>_REF` build inputs
have no default, and `upstream_supports` was yes for all four features while the `scitrera`
publisher's newest upload was still 2026-08-21.

**It needs network.** Run it where Docker Hub, ghcr, Hugging Face and GitHub are reachable; offline it
exits 2 rather than reporting a clean tree, which is the point. Guard: `tests/test_refresh_sweep.py`
(46 tests, stdlib only, every registry call served by a fixture, an unmatched URL is a failure) — the
negative controls are that `revision:` is not a pin, that a missing tag is not `current`, that a
digest-pinned base whose tag moved is *current* while a tag-only `FROM` is *floating*, that an accepted
drift stops gating while a dead acceptance starts, that an empty selection and an unparseable recipe
raise, that `--apply` refuses a dirty tree and leaves `model_revision:` bytes untouched, and that the
`graph_mtp` map flips when the fetched file lacks it.

## diarize-score.py / diarize-fixture.py

`sparkrun`'s benchmarking path measures speed, and every other instrument here scores **text**.
The diarization arm's product is *who spoke when*, so it needs a scorer whose answer is known
before a model is in the loop: `diarize-score.py` computes DER (with missed speech, false alarm
and speaker error reported separately) and JER, and `diarize-fixture.py` generates the reference
it is scored against.

The choices a reader has to be able to check, all of them in the tool's docstring: the
reference→hypothesis speaker mapping is an **exact search over injections**, capped at 8 speakers
(diarization has single-digit speaker counts, so 8! is cheap and Hungarian would be more code for
the same answer; above the cap the tool refuses rather than guessing); the collar (default 0.25 s)
excludes a band on both sides of every *reference* boundary but does not excuse speech past the
band, which stays a false alarm; `--overlap exclude` drops intervals with two simultaneous
reference speakers from the denominator while the default scores them per label; and the scored
region defaults to `[0, latest end over both sides]`, so invented speech past the reference is a
false alarm rather than something clipping hides. Where both sides have speech, one interval costs
one unit of speaker error (the worse side), not two -- otherwise merging two speakers would score
worse than being silent.

Fixtures are **generated, not committed**: a 30 s 16 kHz WAV is ~1 MB of weight nobody reads. Tier A
is two fixed layouts (two-speaker turn taking; three-speaker ending in a 2.5 s A+B overlap) rendered
from closed-form harmonics with the `wave` module and *no random number generator anywhere*, so the
bytes are reproducible on any machine; `--check` regenerates and compares sha256 against
`manifest.json`. Tier B (`--splice a.wav b.wav`) alternates fixed chunks of two real single-speaker
recordings into a labelled dialogue -- the route from a TTS pair to a diarization fixture that is
not hand-labelled.

**What the number does not say.** DER/JER measure "who spoke when" on the fixture. They say nothing
about whether the speech is intelligible, so a drama-3 intelligibility claim still needs an ASR pass
or the owner's ears; and the synthetic tier proves the plumbing, not the model.

Guard: `tests/test_diarize_score.py` (23 tests, stdlib only). Each claim above has a control -- a
perfect hypothesis is exactly 0, a relabelled perfect hypothesis is also 0 with the mapping
asserted, the same pair scores 0.6 with no collar and 0.2 with a 0.25 s collar, a false-alarm-only
hypothesis is DER 2.0 (missed 1 / false alarm 1), a merged pair is speaker error rather than
missed+speaker-error, an empty *file* raises while an empty *in-memory* hypothesis scores 1.0,
`pooled` is 0.25 where averaging would say 0.5, and `--check` goes red on a tampered WAV. The two
shadow-tree mutations used to prove the file fires (mapping disabled: 11 failures including the
relabelling case; collar forced to 0: the two collar tests) are the negative controls of the
controls.

## enable-io-uring.py / enable-io-uring.sh

The only tool here that changes a **machine**: it replaces Docker's built-in seccomp profile for
every container on a node, because that profile is an allowlist and io_uring is not on it.

Why. The vLLM b12x parity route (`DEEPSEEK.md` §17) serves DeepSeek-V4.1-Flash with the Engram table
on disk, and the fork's `DiskTable` opens an io_uring ring — `io_uring_setup` (**425**),
`io_uring_enter` (**426**), `io_uring_register` (**427**). Docker's profile is
`defaultAction: SCMP_ACT_ERRNO` with `defaultErrnoRet: 1` and names none of the three, so all of
them return `EPERM` in a container even though the host kernel allows io_uring. sparkrun's
`executor_config` exposes only `entrypoint`/`user`/`shm_size`/`ulimit`/`cap_add`/`restart_policy`,
so a profile cannot ride with the recipe: the grant has to live in the daemon, as
`"seccomp-profile"` in `/etc/docker/daemon.json`.

Measured 2026-10-26 on all six nodes (docker 29.6.2, Ubuntu 24.04, arm64, 0 containers at the time):

| | before | after |
|---|---|---|
| `docker run --rm` probe | `io_uring_setup(425): ret=-1 errno=1 (Operation not permitted)`, `kernel.io_uring_disabled=0` | `io_uring_setup(425): fd=3 allowed`; `io_uring_enter(426): seccomp allowed (ret=0)`; `io_uring_register(427): seccomp allowed (ret=-1 errno=14)` |
| `docker info` security options | `name=seccomp,profile=builtin` | `name=seccomp,profile=/etc/docker/seccomp-profiles/io-uring.json` |

`errno=14` (`EINVAL`) on `io_uring_register` is an **allowed** verdict: the probe registers no
buffers, so the bad-argument path is reachable — only `EPERM` means seccomp. The probe calls all
three, so a profile that allowed only `io_uring_setup` still fails.

Per node, in this order, each step failing closed (`enable-io-uring.py`):

1. probe → 2. idempotence (daemon already points at a profile with the three grants *and* the probe
passes → `already enabled`, nothing written) → 3. refuse a node with a running container (a daemon
restart stops containers; `live-restore` is off on this fleet) → 4. base profile: a bundled
`default.json` if the engine ships one, else the exact engine version's vendored copy from moby,
else the newest released moby tag's copy (URL + sha256 printed; 2026-10-26 used
`moby/moby/v28.5.2/vendor/github.com/moby/profiles/seccomp/default.json`, sha256
`01536f1d1df938ae611eba20d6349e0de7a99b6ecdee1549427a0b01b8301e28` — engine 29.6.2 has no public
moby tag, and that file's 426-name allow set is identical to `moby/profiles` `main`) → 5. append
**one** `SCMP_ACT_ALLOW` block naming the three syscalls, then assert structurally that nothing else
moved (`validate_modified_profile`) → 6. **pre-flight against the running daemon** with
`--security-opt seccomp=<file>` — the profile must load and the probe must pass before
`daemon.json` is touched → 7. back up `daemon.json`, merge `seccomp-profile` (other keys kept),
`dockerd --validate`, restart Docker, wait for the daemon, re-probe → 8. on any failure after the
restart starts, restore the backup, restart Docker again and exit non-zero.

Caveats worth knowing before re-running:

- **`dockerd --validate` does not look at the profile.** Measured: a missing file *and* a garbage
  `{"foo": 1}` profile both validate `configuration OK`; it only catches daemon.json keys. That is
  why step 6 exists — the profile is proven by a container, not by the config check.
- **The restart is the real cost**: every container on the node stops, hence step 3. The fleet was
  at 0 containers on 2026-10-26, so no node was skipped.
- **The profile replaces the engine default fleet-wide.** A future engine upgrade's newer default
  syscalls do not arrive on their own — re-run after an upgrade (it is idempotent and cheap), and
  the base-profile step then fetches that version's copy.
- **Leftovers**: nothing beyond `/etc/docker/seccomp-profiles/io-uring.json` (all six nodes carry the
  same bytes, sha256 `11b3d8a6…`), the `daemon.json` that had not existed on any node, and the pulled
  `python:3.12-slim` probe image on the three nodes that lacked it. All three are documented here on
  purpose.
- **Rollback**: restore the printed `daemon.json.bak-pre-io-uring-<UTC>` over `/etc/docker/daemon.json`
  and `systemctl restart docker`. On 2026-10-26 no node had a `daemon.json`, so rollback is
  `rm /etc/docker/daemon.json` + restart; the profile file can stay, unreferenced.
- **Not a recipe-side capability.** A recipe or mod still cannot choose a seccomp profile; this is
  fleet configuration, and the `sparkrun` `executor_config` gap is unchanged.

Usage: `SPARKRUN_FLEET_NODES=node-a,node-b tools/enable-io-uring.sh --probe-only` (probe every node,
change nothing, exit 0 only if io_uring is already allowed), then drop `--probe-only` to apply.
**No fleet aliases are compiled in**: the node set comes from `--nodes a,b` (repeatable),
`--nodes-file FILE` (one alias per line, `#` comments allowed) or `$SPARKRUN_FLEET_NODES`, and with
none of the three the script exits 2 — this registry ships to third parties, and
`tests/test_tracked_address_hygiene.py` already gates the address half of that rule. Any other
argument is forwarded to the Python tool (`--probe-image`, `--profile-source`). The orchestrator
pipes the tool over ssh stdin and runs it with `sudo -n python3 -`, so no copy is left on the node.
Exit 0 = all nodes ok (or, with `--probe-only`, allowed), 1 = a failure, 2 = no node list,
3 = a node skipped for running containers.

Guard: `tests/test_enable_io_uring_tool.py` (15 tests, stdlib only). The live run is the evidence
that it works; the guard is what proves the *scope* of the change — gaining exactly the three
syscalls, losing no allow rule, touching no deny rule, `daemon.json` keys preserved, a running
container aborting the node, and a negative control that an unmodified (io_uring-less) profile fails
the structural check.

## task-queue.py

The one tool here that schedules work instead of measuring it. `mad-science/queue.json` is the
tracked queue data (JSON, human-diffable); the owner's policy and the full protocol — schema,
weight arithmetic with the worked 48 h / 24 h example, tier rule, session protocol, the TODO.md
relationship — are `mad-science/QUEUE.md`. In short: `weight = estimate_h − Σ(estimate_h of every
task the task transitively blocks)`, sort ascending within a priority tier, where the tier comes
from `priority_models` in the data file (seeded `[[deepseek-v4.1-flash-1017, dsv4.1-1017],
glm-5.3, glm-5.3-flash]` — a tier may be a list of equivalent tags; unmatched or empty models
fall to a trailing tier). Weights are recomputed from the file on every read, never stored; a
`done` task drops out of the ordering and stops contributing blocking credit, so finishing work
re-sorts the queue by itself.

Commands (`uv run python -B tools/task-queue.py <command>`; `--file` overrides the queue path):

```sh
uv run python -B tools/task-queue.py queue        # the ordered queue: tier, weight, est, blocked sum
uv run python -B tools/task-queue.py queue --json # the same ordering as JSON — a scheduler's plan source
uv run python -B tools/task-queue.py check        # validate only
uv run python -B tools/task-queue.py weight --id X  # one task's arithmetic, line by line
uv run python -B tools/task-queue.py render       # weighted table, for a human
uv run python -B tools/task-queue.py render --board  # the STATUS.md `## Work queue` table (derived)
uv run python -B tools/task-queue.py render --board --stale  # ids whose summary no longer matches its row
uv run python -B tools/task-queue.py graph       # fenced mermaid block: the CONNECTED open work
    # derived from the register, never from the table. Default draws only rows taking part in an
    # edge, in either direction, plus the questions they reach: on 2026-11-08 that is 9 nodes and
    # 6 edges instead of 27 boxes with 18 isolated, because a box wall reads as "nothing depends
    # on anything". `--all` draws every open row and the counts comment says how many the default
    # left out (`12 blocked, 3 edges, 9 prose-gated, 2 question-gated, 1 question, 18 rows not
    # drawn (--all)`), so the omission is visible in the raw markdown. Edges are what the register
    # records: the blocking row's `blocks` (17 over 11 rows, 3 of them between open rows) and
    # `q<n> --> row` for each row whose notes or provenance cite an open question. No colours are
    # baked in: the renderer's own light/dark theme owns fill and text, and the one classDef is
    # the dashed stroke that marks a blocked row with no recorded edge (`no-recorded-edge`, gated
    # by prose, not by a row) — a non-colour channel. Labels are ids, truncated only past 60
    # characters; `--max-nodes` (default 30) is a hard ceiling on the drawn set and prints
    # `%% truncated: N shown of M`. `blocked_by` is a mirror `_relink` rewrites from `blocks`, so
    # `graph` reads `blocks` and warns when the two disagree; the global `--file` works before or
    # after `graph` (`--file X graph` and `graph --file X` read the same register; a subparser
    # default that clobbered the parent's value was measured 2026-11-08).
uv run python -B tools/task-queue.py orphans # open items ADDED since the archive-frozen marker
 # --since <rev> overrides the marker; only items added after it count, so the frozen
 # archive's pre-cutover items are never orphans and a removal cannot net one out
uv run python -B tools/task-queue.py questions # open owner questions from the register
uv run python -B tools/task-queue.py lint       # markdown that will not render (default: the board)
    # also takes FILEs: lint tools/README.md recipes/ornith/README.md
    # a table header with no `|---|---|` row is the defect it exists for: GFM then reads the whole
    # block as one paragraph of pipes (the published board's landed table, 2026-11-03)
    # it also refuses a raw cluster address (RFC 1918 `10.x`, `192.168.x`, `172.16`-`172.31`) or
    # a head/fleet hostname (the `spark-` head and `spark-0N` forms) in the text: the board ships
    # to third parties and `tests/test_tracked_address_hygiene.py` reds the pushed tip for one.
    # Write the `.30`-`.35` shorthand instead. Two such leaks reached main on 2026-11-08; publish
    # refuses them too, and the mirrored patterns are pinned by `tests/test_task_queue_tool.py`.
    # A board (`# Board — generated … ET`) must also carry every `## In flight` state row —
    # `census`, `pool`, `queue`, `window`, `campaign`, `publication` — because the table is state:
    # on 2026-11-11 the 03:14 board had a `| queue |` row, the 03:17 board did not, and the tick
    # that kept that body verbatim published without it through `publish` rc=0, `lint` ok and a
    # green gate. Every other guard compares bytes against a base, and a base already missing the
    # row looks exactly like a good one, so the row set is the only witness. Nodes and the quartet
    # row are parsed but not required: their set is the census's, not the format's.
    # The register's own rules run when the invocation's file is not a markdown target:
    # prep_stale (a researching/authoring claim older than 24 h) and unprepared_boot (a
    # queued/scheduled/running recipe+tp row with no authoring receipt) fail; a blocked row whose
    # blockers are all done, a live blocker outside blocked, and an undrained row are named.
uv run python -B tools/task-queue.py lint --jobs <evidence>  # + running rows vs the census containers
    # the pure `job_gaps` comparison: a running row's `job_id` against the census's
    # `sparkrun_<task>_solo` / `_node_<n>` names. A read younger than 10 minutes only warns (the
    # launch is still resolving its task id), 10-20 minutes fails, and past 20 minutes, with no
    # `at` stamp, no node reads or a failed node read, it is skipped with a stated line.
uv run python -B tools/task-queue.py migrate-summary  # recompute every derived summary_src
uv run python -B tools/task-queue.py publish < new-board  # write the board, refusing a stale one
    # compares the incoming board's `| census |` stamp (title as fallback) against the copy on
    # disk, under `.local/status-board.lock`, and exits 1 without touching it when the disk copy
    # is newer: `flock` serializes writers but cannot stop a slow one that read the census early
    # and wrote late (2026-11-06, a 13:56 ET census landing over a 15:15 ET board). `lint` runs
    # first, so a board that will not render, carries a raw address, or is missing an In flight
    # state row (see `lint` above) is never published.
    # --expect-sha <hex> closes the window the stamp cannot: an in-place peer edit keeps the
    # title, so an equal stamp passes both ways and the whole file is replaced (2026-11-08
    # 11:13, bytes no commit held). Pass the sha the composition was read from and publish
    # exits 1, writing nothing, when the disk file moved; fail-closed when the board is absent.
    # --base <file> is that same read kept as bytes, and it catches the merge side rather than any
    # move: a non-blank line that appeared on disk after the read and is absent from stdin exits 3
    # and writes nothing, because a peer wrote between the read and the write and those lines must
    # be merged in, not regenerated over. Lines already in --base may legitimately disappear (a
    # tick clears the landed table and closes queue rows), so retirement never trips it.
    # One of the two is required: without either, publish exits 1 instead of writing unchecked.
uv run python -B tools/task-queue.py publish --expect-sha "$SHA" --base "$READ" < new-board
    # exit 3 means a merge — re-read the board, fold the named lines in, publish again. Exit 1 is
    # the tool's other refusal class (bad markdown, a raw cluster address, a newer stamp, a moved
    # sha, no guard flag) and never means a peer wrote during the publish.
uv run python -B tools/task-queue.py add --id X --title "…" --estimate-h 2 \
    --blocks A,B --model dsv4.1-1017 --node-cost quartet --provenance "TODO.md §ds4"
    # --blocked-by A,B is the reverse edge, for adding a dependent before its blocker exists
    # --evidence PATH records the receipt that proves the task landed
    # --recipe PATH --tp N --env KEY=VALUE (repeatable) make the row machine-runnable: a campaign
    # boots exactly those rows, so `recipe` must be a tracked `recipes/<lane>/<arm>.yaml`, `tp`
    # 1/2/4 and equal to --node-cost, and half a triple (tp without recipe) is refused
    # `env` reaches run-arm as environment, so a one-off override needs no new recipe:
    # --env 'ARM_OPTS=-o parallel=10' (plain, word-split) or, for a value containing spaces,
    # --env $'ARM_OPTS=-o\x1fextra_args=--moe-runner-backend marlin' (unit-separated $'\x1f'
    # between fields, each taken whole). Recorded verbatim in the receipt's arm_opts.txt,
    # `(none)` when unset.
uv run python -B tools/task-queue.py update --id X --state running --claimed-by <session> --job-id <job>
 # claiming stamps claimed_at (UTC) and names the literal job (`check` refuses a running row with
 # no job id); the fleet campaign seeds it with the attempt's run id and upgrades it from
 # task-id.txt once the launch names its container
 # --estimate-h/--title/--notes/--blocks/--model also update
 # --unset FIELD[,FIELD] (repeatable) deletes optional keys before validation, so a red register
 # can be repaired (a retired recipe): required fields are refused; --id a,b with --unset repairs
 # several rows in one write, which whole-file validation otherwise makes impossible one at a time
uv run python -B tools/task-queue.py update --id X --state scheduled --scheduled-by <dispatcher> --window <name>
 # the dispatcher's assignment, released by any exit from `scheduled`; the window is required too,
 # and a worker then claims it with --state running --claimed-by <worker> --job-id <job>
uv run python -B tools/task-queue.py add --state ask --id ask-X --title "Ask: …" --blocks X
 # an owner question as its own root row: no blocked_by, no recipe/tp/env. The rows that need the
 # answer are `blocked` with an edge to it, so the graph shows the chain to empty
uv run python -B tools/task-queue.py add --state backlogged --id idea-X --title "…"
 # the idea bucket: estimate_h defaults to 0, provenance/notes/model/node_cost may be empty, and
 # recipe/tp/env are refused until it is scoped; move it to researching (a claim + notes) or queued
 # (an estimate + provenance) when it is real work
uv run python -B tools/task-queue.py update --id a,b,c --state blocked
 # several ids with --state (and/or --unset) is the repair form: whole-file validation means a red
 # register can only be fixed in one write
uv run python -B tools/task-queue.py done --id X --evidence <receipt>
 # state=done, claim fields cleared; a running close requires evidence, a pre-running close must
 # start with `retired:` (a skip with its reason). The job id stays as history
uv run python -B tools/task-queue.py block --id X     # manual external gate (state flip, not an edge)
uv run python -B tools/task-queue.py unblock --id X   # back to queued
```

Exit codes: 0 ok, 1 data/validation error (message on stderr), 2 usage error (argparse). The tool
fails closed — duplicate ids, a dangling `blocks`/`blocked_by` ref, a cycle (message prints the
cycle path), a missing/non-numeric/negative `estimate_h` (0 only on `backlogged`), a bad
`state`/`node_cost`, a stored `blocked_by` drifted from its derived mirror, any row outside
`researching`/`authoring`/`running` still carrying claim fields (repair with `update --id <id>`,
which clears them before validating), a claim state with no `claimed_by`/`claimed_at` or no
`notes`, a `blocked` row naming no blocker, an `ask` row with a blocker or with `recipe`/`tp`/`env`,
a `scheduled` row with no `scheduled_by`/`window`, a `running` row with no `job_id`, a `queued` row
with no `provenance`, a `backlogged` row with `recipe`/`tp`/`env`, a `done` row carrying a `job_id`
but no `evidence`, or an
unresolvable/untracked `recipe`, a bad `tp`, a `tp`/`node_cost` disagreement, a non-string
`env`, or a register that changed on disk between this command's read and its write (a peer
writer — the message names the row and nothing is written) all exit 1 naming the offending id.
There are no silent defaults: the queue never guesses an estimate or invents a dependency.

Caveats:

- **`blocked_by` is a stored mirror, not an independent field.** The tool rewrites it on every
  mutation; hand-edited divergence fails `check` with the exact diff (`rerun update` fixes it).
- **A stale writer loses, loudly.** `load` stamps the bytes it read and `_save` compares them with
  the file immediately before the atomic replace; when a peer rewrote the register in between, the
  command exits 1 naming the row and writes nothing, so the peer's new row and claim survive and the
  stale title/state is never applied. Rerun the command — it re-reads. A single writer is unaffected.
- **`state: blocked` is the live-blocker state** (owner directive 2026-11-22). It must name at
  least one `blocked_by`, and an owner input is a row of its own (`add --state ask`), not a prose
  marker; `lint` reports a hold whose blockers are all `done` as stale.
- **Estimates are hours and are the mechanism's fuel.** An uncertain estimate carries
  `estimate: provisional` in `notes`; refusing to queue work with no stateable estimate is the
  protocol, not a tool bug.
- **The seed's `priority_models` carries both DeepSeek spellings** because the registry uses
  `dsv4.1-1017` as shorthand; matching is case-insensitive exact-tag, never substring, so a new
  spelling needs its own entry (or a shared tier list) in `queue.json`.

Guard: `tests/test_task_queue_tool.py` (stdlib only) — weight arithmetic simple and
transitive, the owner's 48/24 example, done-releases-credit, the three-tier override with both
tag spellings, the 2-cycle negative control (library and CLI exit code), dangling ref, missing
and non-numeric estimates, and `check`/`queue` exiting 0 on the tracked seed.

## task-queue.py graph

`graph` prints one fenced mermaid block derived from the register (never from the board). Two edge
tiers: `-->` for a blocker and `-.->` for the runner that drains a row, with one node per distinct
drainer — a `running` row's `claimed_by`, a `scheduled` row's `scheduled_by`, the fleet campaign for
a queued `recipe`+`tp` row, the session director for queued session work, the owner for an `ask`. A
runner's label carries how many rows it would drain — unblocked and unclaimed, never a blocked row.
A row with neither a live blocker nor a runner is a
defect: the block draws it dashed under `--all`, and the command exits non-zero naming it (the same
finding `lint` reports). `done` rows are history and need `--all`.

## session-director.py

The dispatcher for register rows that need no fleet (`campaign/DESIGN.md` §"Session/code director"):
a doc sweep, a tool change, a measurement from existing receipts. It never edits `queue.json`; every
write is a `task-queue.py` call, so a register the tool refuses is never written here either.

```sh
uv run python -B tools/session-director.py --once --dry-run          # what it would hand out
uv run python -B tools/session-director.py --once --dispatcher-name worker-a --limit 1
uv run python -B tools/session-director.py --dispatcher-name worker-a --interval 60
```

It reads `queue --json` (the register's own weighted order, never re-derived) and takes rows that are
`queued`, carry no `recipe`/`tp` (a fleet row is the campaign's), have no live blocker, are not an
`ask`, and are inside `--lane`/`--model` if given. Assignment is
`update --state scheduled --scheduled-by session-director:<name>` plus one JSONL line in
`.local/session-director/<name>.jsonl` (`{row, worker, at, attempt}`). `--limit` defaults to 1, so
the live path is one row; `--assign-timeout` (minutes, default 30) returns an unclaimed `scheduled`
row to `queued` with a note naming the worker and the age. `--dispatcher-name` is required for a real
run. Exit codes: 0 ok, 1 the register or a write failed (the message names the row), 2 usage.

It never boots, leases, touches a `running` row, opens a `blocked` row, answers an `ask`, or writes
`done`. The worker side is two commands: claim with `update --id X --state running --claimed-by
<name>`, return with `done --evidence <receipt>` / `queued` / `blocked`.

Guard: `tests/test_session_director.py` — selection and its excluded shapes, a real-tool assignment
with its log line, idempotency, expiry, `--limit 1`, the never-list, a red register reported not
written, and the CLI's dry-run and named-run paths.

## board-tick.py

One tick is `lock -> census -> render -> write -> commit -> gate -> push`. The tick reads the live
register from the worktree (`mad-science/queue.json` on disk), not from `origin/main`. The worktree
has the uncommitted claims and running tasks that are the correct state to render. Only
`mad-science/STATUS.md` is committed; the register is never touched. There is no merge step — the
tick never calls `git merge` or `git fetch`.

**The scheduler is a user timer, not a session.** The omp extension's per-session timer dies with
its session and needs a restart to come back; measured 2026-11-22 its log stopped at 04:50Z and the
board went stale from 07:02 ET with nothing left to fire it. The unit files are tracked:

```sh
# from the registry checkout
cp tools/systemd/sparkrun-board-tick.{service,timer,path} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now sparkrun-board-tick.timer sparkrun-board-tick.path
systemctl --user list-timers sparkrun-board-tick.timer    # NEXT / LAST / PASSED
systemctl --user list-paths sparkrun-board-tick.path      # one CONDITION PATH UNIT
systemctl --user start sparkrun-board-tick.service        # one tick now
journalctl --user -u sparkrun-board-tick.service -n 40 --no-pager
```

`OnCalendar=*:0/12` fires every twelve minutes and `Persistent=true` catches up one missed fire.

**The timer is the heartbeat; the path unit is the event trigger.** `sparkrun-board-tick.path`
watches `mad-science/queue.json` with `PathChanged=` and starts the same service the moment the
register changes shape, so a state flip no longer waits up to twelve minutes for a fire. It watches
the file, not the `mad-science/` directory: the tick rewrites only `STATUS.md` and never the
register, so a fire cannot re-trigger itself. A change that lands while a tick is running is
coalesced by systemd and published by the next timer fire — the tick compares the register sha256
against the last board commit, so a missed trigger is late, never lost.

The service is `Type=oneshot`, `WorkingDirectory` the checkout, with `PATH`/`HOME` set explicitly so
`uv`, `gh` and `git` resolve, and `TimeoutStartSec=900` so a wedged tick cannot block the next.

**The gate makes that cadence free.** A fire does work only when one of these holds:

1. **a Mad Science session is running** — a declared window (`.local/fleet-window.lock`, or its
   legacy `.scratch/` twin) or a live lease in `.local/fleet-leases.json`. Both are the repo's own
   mechanisms; the tick invents no new marker.
2. **the worktree register changed** since the last evidence file — the tick compares the sha256
   of the current `mad-science/queue.json` against the `register.sha256` stored in the most recent
   `.local/board-evidence/<stamp>.json`. The comparison is entirely local — no `git log` on origin.

Otherwise the tick appends `{"outcome": "skipped:idle"}` to `.local/board-tick.jsonl` and exits 0
with no census, render, write or commit. `--force` runs a deliberate refresh; `--dry-run` renders
only and bypasses the gate. The flock is unchanged, so a timer fire and a session's manual tick
serialise: the loser writes `skipped:busy` and exits 0.

**Running the tick is not publishing the board** (owner direction 2026-12-02). A session mark
alone buys the census and the render; the commit and push need one of:

* **the register changed** since the last board commit — the current `mad-science/queue.json`
  sha256 against the `register_sha` of the last board-shipping ledger record;
* **the last board commit is an hour old** — one `published:heartbeat`, so a draining queue keeps
  a fresh census at most hourly instead of committing on every twelve-minute fire;
* **`--force`** — a deliberate refresh, publish regardless.

A young board whose register has not moved writes `rendered-not-published` and commits nothing;
its record names the session mark in `reason`. The decision lives entirely in this clone's
`.local/board-tick.jsonl`, so a fresh clone publishes once to seed it.

**Push discipline:** the tick pushes `HEAD:main` after the commit. If the push is rejected as
non-fast-forward (origin moved), the tick writes `failed:push` to the ledger and exits 0 — it never
force-pushes. The next fire retries.

Guard: `tests/test_board_tick.py` — one publishes and the loser says busy (plus the no-flock
negative control), `--dry-run` commits nothing, `--needs-summary` takes no lock, only STATUS.md
is committed (queue.json is never added), a dirty worktree does not block, the gate detects a
register change from the worktree snapshot, a held window renders without committing while the
board is young, a register change or `--force` commits, an hour-old board publishes one
`published:heartbeat`, the idle fleet still skips, and a non-fast-forward push is reported
without crashing.

## upgrade-picom.sh

**The image pin is one value, recomputed in three places.** `tools/upgrade-picom.sh
--image picom|aneda --host <build-node>` builds `Dockerfile.<image>-ds41f` natively on the named
GB10 node (the host is an argument — a tracked file carries no address), pushes the fixed tag
`ghcr.io/littlecedar/<pkg>:ds41f-<short7>`, proves the digest anonymous, then moves the pin sites.
The fingerprint `F` is the `sha256` of the sorted `sha256sum` lines of the Dockerfile plus every
patch its `COPY … /tmp/` line names. The script computes it, passes it as `--build-arg BUILD_SHA`,
and the image's build stage recomputes it from the same context and fails on an empty or
mismatched value; the runtime stage carries it as `littlecedar.build-sha` and `/opt/picom/build-sha`.
So a series that changed cannot rebuild under an old pin, and `already at target` is provable: the
refs equal the target, the pinned digest resolves anonymously, and its labels equal `F` and `@<commit>`.

**Classification is the state.** The fixed tag is the only state, no journal: `already at target`
(exit 0), `resume` (the tag on the host or in the registry already carries `F` and `@<commit>`, so
skip the build — or build and push — and go to the pin), or `build`. Refusals exit 2: a dirty
`recipes/ds4/`, a short sha, a commit not on `main`, sites that disagree, an empty or
unrecomputable `F`, a non-arm64 host, under 30 GB free, a Dockerfile without the fingerprint block,
or a pin site that moved since classification (nothing is written). Build/probe failures exit 3;
the push and the anonymous gate exit 4 — the token call must answer 200 and
`DOCKER_CONFIG=$(mktemp -d) docker manifest inspect <repo>@<digest>` must resolve. A non-blocking
flock on `${TMPDIR:-/tmp}/upgrade-picom.lock` refuses a second run.

**Aneda is tagged by `recipes/ds4/aneda.version`, not by the commit** (track-the-upstream-base:
major and minor follow upstream, patch counts this registry's rebuilds). The script requires the
file to hold exactly one `major.minor.patch` line, tags the image `<version>`, passes
`--build-arg ANEDA_VERSION`, and treats a version bump alone — same commit, same series — as
`build`. The image carries both the version (`org.opencontainers.image.version`,
`/opt/picom/aneda-version`) and the fingerprint; `already at target` needs both labels.
Picom stays commit-tagged (`ds41f-<short7>`) with no version argument.

**`--dry-run` and `--print-fingerprint` are the no-hardware hooks.** The first does the reads and
prints the classification (it may omit `--host`); the second prints `F` and exits 0, which is what
`tests/test_upgrade_picom.py` pins against an independent Python computation and against the
Dockerfile's own recompute `RUN`.

## fleet-fence.py

**One command over the fleet's claim ledger.** `.local/fleet-leases.json` is the only claim for a
multi-machine boot (`campaign/DESIGN.md` §Supervision): a live `leases` record holds its ranks until
it expires, and a `fenced` record holds a production serve's ranks **permanently** — every
placement path refuses a fenced host by name, and `acquire` refuses it even with `--takeover`.
This tool writes that document in its owner's shape, under the owner's own sibling lock, so
declaring a reservation no longer means hand-editing shared JSON:

```
tools/fleet-fence.py fence <node>... --for "<workload>" --reason "<why>" [--by <who>]
tools/fleet-fence.py release <node>... [--reason "<why>"] [--force]
tools/fleet-fence.py list
tools/fleet-fence.py check <node>...        # exit 3 = fenced, 0 = open, 2 = cannot prove
```

`--ledger`, `--fleet`, `--nodes` and `--by` are option overrides for tests and for a checkout with
no `.local/fleet.yaml`.

**What is written.** The tool itself only reads: `fence` and `release` check the ledger, the fleet
sources and the exact host set (the refusals below), then run `campaign/bin/campaign lease
--fence/--unfence --repo-root <checkout>`, so the campaign's `Ledger` takes the sibling lock and
lands the record (or the removal's `fence_log` entry) through its atomic write. A `production`
fence's removal needs `--force`, which the tool passes through.

**The refusals are the point.** A fence whose `--for` workload begins with `production` is a
production reservation and `release` refuses it without `--force`, naming what it protects. A
missing, unreadable or invalid ledger refuses every command with exit 2 — never an empty fleet.
`fence` refuses a host no fleet source names (the ledger's own records, the declared-window lock,
`.local/fleet.yaml`'s `research:` list, `CAMPAIGN_HOSTS`, or `--nodes`). `check` is the launcher
gate: it prints the fence text and exits 3 for a fenced node, exits 0 for an open one, and exits 2
when it cannot prove the ledger is readable.

**`list` is the scheduler's view**, one row per node with `node, state, who, since, reason`, read
from the same files the drip reads: a `production`/`fenced` record outranks a live `lease`, which
outranks a declared-window hold (`window`), and everything else is `free`. `release` re-reads after
its write and prints each released node's new state, so "what will now be scheduled there" is
answered from the files, not from the tool's optimism. Guarded by `tests/test_fleet_fence.py`.

