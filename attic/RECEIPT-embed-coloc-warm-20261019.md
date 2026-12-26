# Receipt: embed-coloc-warm-20261019

- **Source:** `.30` — `/home/red/benchmarks/embed-coloc-warm-20261019/`
- **Date:** 2026-10-19
- **Size:** 18 files, 113,752 B (172.0 KB on disk)
- **Cited by:** `attic/DONE.md`

Budget-boundary probes for adding JEV-9B beside the embed+rerank pair on `.34`.

- Embed and rerank start rc=0; pair memory: 77 used / 43 available GiB
  (`mem-pair.txt`), matching the measured ~74 GiB runtime hold.
- JEV at `gpu_memory_utilization=0.16` fails: `ValueError: max_num_seqs (256)
  exceeds available Mamba cache blocks (57)` — needs the `max_num_seqs: 32`
  knob, not 0.16.
- JEV at 0.35 fails: free memory 40.86/121.69 GiB is less than desired
  42.59 GiB; `jev035 rc=124`, probes empty (`rc=7`).
- Idle memory read 117 GiB available before and after cleanup.

**Verdict:** failed arms — working floor is ~0.20 with `max_num_seqs: 32`;
0.16 has negative KV space and 0.35 is refused against the pair's ~42 GiB
available. The successful three-way lives in `embed-coloc-final2-20261019/`
and `embed-coloc30-20261019/`.
