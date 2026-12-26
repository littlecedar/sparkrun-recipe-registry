# Receipt: decision-revision-20261014

- **Source:** `.30` — `/home/red/benchmarks/decision-revision-20261014/`
- **Date:** 2026-10-14
- **Size:** 4 files, 6,283 B (20.5 KB on disk)
- **Cited by:** `attic/decision/AGENTS.md`; `attic/decision/DECISION-MODELS-RESEARCH.md`; `attic/DONE.md`

Revision-drift check for the vllm-srun runtime's built-in decision models.

- Question: does the vllm-srun golden check pin its own validation revisions or
  accept newer ones? Answer: it pins its own; Hub `main` differs only cosmetically.
- `golden-probe.txt`: both inspected entries (`Decision-2.0-Kai-0.6B`,
  `Decision-2.0-Sol-2B`) attach `golden_answers` at their built-in pin revision
  (`golden(unknown sha)` returns `{}`); Sol-2B also pins `kernel_choices`
  (`rocm:gfx942`), Kai has none; recorded entry revisions equal the pins.
- `hub-tree-diff.txt`: pin vs `main` file inventories are 36/36 and 37/37 with
  the only content difference `assets/banner.png` in each repo.
- `models.txt`: the image's built-in pin table (30 entries across
  Decision-1.0/2.0, d3, Vela and encoder families, with parameter counts and
  revisions).

**Verdict:** the runtime pins its own validation revisions; no drift risk from
Hub `main`.
