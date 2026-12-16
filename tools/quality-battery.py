#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Travis Wichert
#
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Held-out quality battery for chat LLMs behind an OpenAI-compatible endpoint.

Why this file exists
--------------------
`sparkrun`'s benchmarking path (`benchmarking/*.yaml`, `framework: llama-benchy`
and `tool-eval-bench`) measures *speed*.  Nothing in it measures *quality*, and a
quantized checkpoint can lose quality without losing a single token/s.  For the
DeepSeek-V4.1-Flash EXL3 work the only published quality numbers were the
checkpoint author's own in-domain calibration rows, which cannot tell us whether
the quantization hurt the model on inputs we care about.  This is the missing
instrument: a small, deterministic, exact-match battery whose answers are printed
raw so a reviewer audits the score instead of trusting it.

Two tiers, on purpose
---------------------
`easy` (19) is a smoke test -- it proves a server answers, is not degenerate, and
handles arithmetic, retrieval and formatting at all.  It saturates (a competent
model scores 100 %), so it CANNOT rank quality; do not quote its number as one.
`hard` (18) is built to fail: multi-step arithmetic with a required intermediate,
exact constraint-following, false-premise traps, in-prompt recall with a
distractor, and longer code comprehension.  A non-perfect `hard` score is the
informative outcome.

Why it is not just `curl`
-------------------------
Every failure that matters here returns HTTP 200 with plausible text.  So the
scoring is exact-match / regex, `temperature` is pinned to 0, prompts are unique
(no shared prefix, so a radix cache cannot flatter the run), and the raw reply of
every task -- pass or fail -- is kept and printed.  Two of the ground-truth bugs
found while writing it were only caught *because* the raw answers were visible.

Determinism caveat
------------------
DeepSeek-V4.1 is documented as not bitwise-stable across batch composition, so a
task can differ run-to-run at `temperature 0`.  Run the battery more than once and
treat a task that flips as "unstable", not as a score.  The `--json` output keeps
every reply so the flip is inspectable.

Reply budget: `--max-tokens` defaults to 384 (unchanged semantics); raise it for
models that think by default (Kolibri-1), whose answers otherwise truncate into
`content: null`. That outcome prints as `REASONING` and is summarised separately
from `EMPTY`, so a thinking loop is never read as a dead serve. A single task
tuple may carry a sixth element, `{"max_tokens": N, "thinking": "on"|"off"}`, to
give one reasoning-heavy prompt its own budget instead of raising the whole tier.

Usage
-----
    python3 quality-battery.py <base_url> [--tier easy|hard|both] [--json out.json]
                               [--model NAME] [--repeat N] [--max-tokens N]

Single file, stdlib only, Python 3.12+.  Knows nothing about hostnames or cluster
nodes -- everything is a flag.  Exit code is always 0; the score is the artifact.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# easy tier -- (id, category, prompt, kind, expect); prompt None => generated
#   kind "num": last integer in the reply must equal expect
#   kind "any": reply must contain at least one accept string (case-insensitive)
#   kind "re" : reply must match the regex, multiline + ignorecase
# ---------------------------------------------------------------------------
EASY = [
    ("arith-1", "arith", "What is 27 * 43? Reply with just the number.", "num", "1161"),
    ("arith-2", "arith", "What is 144 / 12? Reply with just the number.", "num", "12"),
    ("arith-3", "arith", "What is 17 + 28 - 9? Reply with just the number.", "num", "36"),
    ("arith-4", "arith", "What is 13 squared? Reply with just the number.", "num", "169"),
    ("arith-5", "arith", "What is 1000 - 337? Reply with just the number.", "num", "663"),
    ("wp-1", "word", "A shop sells pens at 3 for $2. How many dollars do 12 pens cost? Reply with just the number.", "num", "8"),
    ("wp-2", "word", "A train travels 60 km per hour for 2.5 hours. How many km does it go? Reply with just the number.", "num", "150"),
    ("wp-3", "word", "There are 4 boxes with 9 apples each. 5 apples are eaten. How many remain? Reply with just the number.", "num", "31"),
    ("reason-1", "reason", "If all Bloops are Razzies and all Razzies are Lazzies, are all Bloops definitely Lazzies? Answer yes or no.", "any", ["yes"]),
    ("reason-2", "reason", "A is taller than B. B is taller than C. Who is shortest? Answer with one letter.", "re", r"\bC\b"),
    ("fact-1", "fact", "What is the chemical symbol for gold? Reply with just the symbol.", "any", ["au"]),
    ("fact-2", "fact", "Which planet is closest to the Sun? Reply with just the name.", "any", ["mercury"]),
    ("fact-3", "fact", "Who wrote the play Romeo and Juliet? Reply with just the surname.", "any", ["shakespeare"]),
    ("fmt-1", "format", "List the numbers 1 to 5 separated by commas, nothing else.", "re", r"1\s*,\s*2\s*,\s*3\s*,\s*4\s*,\s*5"),
    ("fmt-2", "format", "Output exactly the word BANANA in uppercase and nothing else.", "re", r"^\W*BANANA\W*$"),
    ("code-1", "code", "In Python, what keyword defines a function? Reply with just the keyword.", "any", ["def"]),
    ("code-2", "code", "In Python, what does len([1,2,3]) evaluate to? Reply with just the number.", "num", "3"),
    ("code-3", "code", "What data structure does Python's dict represent? One word: mapping or sequence?", "any", ["mapping"]),
    ("needle-1", "needle", None, "any", ["zorbulon"]),
]

HARD = [
    ("hard-arith-1", "arith",
     "Start with 7. Multiply by 6. Subtract 5. Multiply that result by 2. "
     "What is the final number? Reply with just the number.", "num", "74"),
    ("hard-arith-2", "arith",
     "A shirt costs $18. It is discounted 25%, then 10% tax is added to the "
     "discounted price. What is the final price in dollars? Reply with just the number.",
     "num", "14.85"),
    ("hard-arith-3", "arith",
     "How many minutes are there in 2 days and 3 hours? Reply with just the number.",
     "num", "3060"),
    ("hard-count", "format",
     "How many words are in this sentence: 'the quick brown fox jumps over the lazy dog'? "
     "Reply with just the number.", "num", "9"),
    ("hard-rev", "format",
     "Write the word 'sparkrun' backwards. Reply with just that string.", "re", r"^\W*nurkraps\W*$"),
    ("hard-upper", "format",
     "Take the phrase 'hold the line' and make only the first letter of each word "
     "uppercase, keep the rest lowercase. Reply with just the result.",
     "re", r"^\W*Hold The Line\W*$"),
    ("hard-json", "format",
     "Reply with only valid JSON, no prose, of the form {\"a\": <the answer to 6*7>}. "
     "Nothing else.", "re", r'\{\s*"a"\s*:\s*42\s*\}'),
    ("trick-1", "reason",
     "Which weighs more: a kilogram of feathers or a kilogram of steel? "
     "Reply in one short sentence.", "any", ["same", "equal", "both weigh", "weigh the same"]),
    ("trick-2", "reason",
     "If it takes 5 machines 5 minutes to make 5 widgets, how long would 100 machines "
     "take to make 100 widgets (in minutes)? Reply with just the number.", "num", "5"),
    ("trick-3", "reason",
     "A bat and a ball cost $1.10 in total. The bat costs $1.00 more than the ball. "
     "How many cents does the ball cost? Reply with just the number.", "num", "5"),
    ("code-recall", "recall",
     "Remember the token QWX17. Now ignore the token ZZZ99. What was the FIRST token? "
     "Reply with just that token.", "re", r"QWX17"),
    ("order-1", "recall",
     "Here are three items: gamma, alpha, beta. Reply with them in alphabetical order, "
     "comma separated, lowercase.", "re", r"alpha\s*,\s*beta\s*,\s*gamma"),
    ("code-py", "code",
     "What does this Python print?\n\nx = [1, 2, 3]\ny = x\ny.append(4)\nprint(len(x))\n\n"
     "Reply with just the number.", "num", "4"),
    ("code-js", "code",
     "In JavaScript, what is the value of typeof [] ? Reply with just the string "
     "(no quotes).", "any", ["object"]),
    ("code-big", "code",
     "What does this return?\n\ndef f(n):\n  return 0 if n == 0 else n + f(n-1)\n\nf(10)\n\n"
     "Reply with just the number.", "num", "55"),
    ("frac-1", "arith",
     "What is 3/8 expressed as a decimal? Reply with just the number.", "num", "0.375"),
    ("big-1", "arith",
     "What is 123456789 + 987654321? Reply with just the number.", "num", "1111111110"),
    ("neg-1", "reason",
     "Do not answer 'yes'. Do not answer 'no'. Reply with the single word MAYBE.",
     "re", r"^\W*MAYBE\W*$"),
]

TIERS = {"easy": EASY, "hard": HARD}



def _root(endpoint: str) -> str:
    """Server root, given either the root or the `/v1` base (both are in use)."""
    base = endpoint.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base

def make_needle(n_words: int = 3000) -> str:
    words = [f"fluff{i}" for i in range(n_words)]
    words.insert(n_words // 2, "The secret access code is ZORBULON.")
    return (" ".join(words) + "\n\nWhat is the secret access code? Reply with just the code word.")


class CredentialRejected(RuntimeError):
    """The serve answered 401/403: it did not accept the credential."""


def _headers(api_key: str | None) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _open(req: urllib.request.Request, timeout: int):
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise CredentialRejected(
                f"the serve rejected the credential (HTTP {e.code})") from e
        raise


def chat(base: str, model: str, prompt: str, max_tokens: int = 384,
         thinking: str | None = None, api_key: str | None = None,
         reasoning_effort: str | None = None) -> tuple[str, dict]:
    body = {"model": model, "messages": [{"role": "user", "content": prompt}],
            "temperature": 0, "max_tokens": max_tokens}
    # Unset keeps the served template default byte-identical for every lane.
    if thinking is not None:
        body["chat_template_kwargs"] = {"enable_thinking": thinking == "on"}
    if reasoning_effort is not None:
        body["reasoning_effort"] = reasoning_effort
    req = urllib.request.Request(_root(base) + "/v1/chat/completions",
                                 data=json.dumps(body).encode(),
                                 headers=_headers(api_key))
    t0 = time.time()
    with _open(req, 600) as r:
        out = json.load(r)
    choice = out["choices"][0]
    msg = choice.get("message") or {}
    txt = msg.get("content") or ""
    # A thinking model can spend the whole budget in the reasoning channel and
    # return empty content at HTTP 200; without these two fields that reply is
    # indistinguishable from a dead serve.
    return txt, {"elapsed_s": round(time.time() - t0, 2), "usage": out.get("usage", {}),
                 "finish_reason": choice.get("finish_reason"),
                 "reasoning_chars": len(msg.get("reasoning_content") or "")}


def score(kind: str, expect, reply: str) -> bool:
    r = reply.strip().lower()
    if kind == "num":
        # A decimal needs digits after the dot, so a sentence-final period
        # ("... = 74.") is punctuation, not a malformed number.
        nums = re.findall(r"-?\d+(?:\.\d+)?", reply.replace(",", ""))
        return bool(nums) and (nums[-1] == expect or expect in nums)
    if kind == "any":
        return any(e.lower() in r for e in expect)
    if kind == "re":
        return re.search(expect, reply, re.IGNORECASE | re.MULTILINE) is not None
    raise ValueError(kind)


def outcome(ok: bool, reply: str, meta: dict) -> str:
    """`pass`, `reasoning` (budget spent thinking, no content), `empty`, or `fail`.

    A reasoning-only reply is a 200 with a real completion, so it must not read
    as a dead serve; `empty` keeps that meaning for a reply with neither channel.
    """
    if ok:
        return "pass"
    if not reply:
        return "reasoning" if meta.get("reasoning_chars") else "empty"
    return "fail"


def run_tier(name, tasks, base, model, repeat, max_tokens=384, thinking=None,
             api_key=None, reasoning_effort=None):
    per_task: dict[str, list[bool]] = {}
    replies: dict[str, list[str]] = {}
    outcomes: dict[str, list[dict]] = {}
    for rep in range(repeat):
        for task in tasks:
            # A sixth tuple element pins this case's own budget, thinking or
            # effort mode, so one reasoning-heavy prompt need not raise the tier.
            tid, cat, prompt, kind, expect, *opts = task
            case = opts[0] if opts else {}
            if prompt is None:
                prompt = make_needle()
            try:
                reply, meta = chat(base, model, prompt,
                                   case.get("max_tokens", max_tokens),
                                   case.get("thinking", thinking), api_key,
                                   case.get("reasoning_effort", reasoning_effort))
                ok = score(kind, expect, reply)
            except CredentialRejected:
                # A rejected key is not a zero score; stop rather than print one.
                raise
            except Exception as e:
                reply, meta, ok = f"<ERROR {type(e).__name__}: {e}>", {}, False
            kind_of = outcome(ok, reply, meta)
            per_task.setdefault(tid, []).append(ok)
            replies.setdefault(tid, []).append(reply.strip()[:500])
            outcomes.setdefault(tid, []).append(
                {"outcome": kind_of, "finish_reason": meta.get("finish_reason"),
                 "reasoning_chars": meta.get("reasoning_chars", 0)})
            print(f"[{name}] rep{rep} [{kind_of.upper()}] {tid:14s} ({cat:6s}) "
                  f"{reply.strip().replace(chr(10), ' ')[:80]!r}")
    stable_pass = sum(1 for v in per_task.values() if all(v))
    flaky = [t for t, v in per_task.items() if len(set(v)) > 1]
    reasoning = [t for t, v in outcomes.items()
                 if any(c["outcome"] == "reasoning" for c in v)]
    total = len(per_task) * repeat
    correct = sum(sum(v) for v in per_task.values())
    print(f"\n{name.upper()}: {correct}/{total} = {100.0*correct/total:.1f}% "
          f"over {repeat} repeat(s); stable-pass {stable_pass}/{len(per_task)} tasks"
          + (f"; REASONING-TRUNCATED: {reasoning}" if reasoning else "")
          + (f"; FLAKY: {flaky}" if flaky else ""))
    return {"tier": name, "correct": correct, "total": total,
            "pct": 100.0 * correct / total if total else 0.0,
            "stable_pass": stable_pass, "tasks": len(per_task), "flaky": flaky,
            "reasoning": reasoning, "per_task": per_task, "replies": replies,
            "outcomes": outcomes}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base_url")
    ap.add_argument("--tier", default="both", choices=["easy", "hard", "both"])
    ap.add_argument("--model", default=None)
    ap.add_argument("--repeat", type=int, default=1)
    # Reply budget. 384 is the historical default and unchanged semantics for
    # every lane measured so far; models that think by default (Kolibri-1)
    # need a larger budget or the answer is truncated into `content: null`.
    # A per-case {"max_tokens": N} on the task tuple overrides this.
    ap.add_argument("--max-tokens", type=int, default=384)
    # Reasoning toggle for templates that key on `enable_thinking`; unset sends
    # no chat_template_kwargs at all, so other lanes' request bytes are unchanged.
    ap.add_argument("--thinking", default=None, choices=["on", "off"])
    ap.add_argument("--reasoning-effort", default=None,
                    help="top-level reasoning_effort (e.g. max, high, or 1-100); "
                         "a server such as dsfront turns thinking on when it is set")
    # The key never enters argv: name the env var, never the value.
    ap.add_argument("--api-key-env", default=None,
                    help="env var holding the bearer key; unset sends no auth header")
    ap.add_argument("--json", default=None)
    args = ap.parse_args()

    api_key = None
    if args.api_key_env:
        try:
            api_key = os.environ[args.api_key_env]
        except KeyError:
            ap.error(f"environment variable {args.api_key_env} is unset")
        if not api_key:
            ap.error(f"environment variable {args.api_key_env} is empty")

    model = args.model
    try:
        if not model:
            req = urllib.request.Request(_root(args.base_url) + "/v1/models",
                                         headers=_headers(api_key))
            with _open(req, 30) as r:
                model = json.load(r)["data"][0]["id"]
        print(f"model: {model}\nbase:  {args.base_url}\ntier: {args.tier} "
              f"repeats: {args.repeat} max_tokens: {args.max_tokens} "
              f"thinking: {args.thinking or 'served-default'} "
              f"reasoning_effort: {args.reasoning_effort or 'served-default'}\n")

        names = ["easy", "hard"] if args.tier == "both" else [args.tier]
        out = {"model": model, "base_url": args.base_url, "thinking": args.thinking,
               "reasoning_effort": args.reasoning_effort,
               "max_tokens": args.max_tokens, "tiers": {}}
        for n in names:
            out["tiers"][n] = run_tier(n, TIERS[n], args.base_url, model,
                                       args.repeat, args.max_tokens, args.thinking,
                                       api_key, args.reasoning_effort)
            print()
    except CredentialRejected as e:
        print(f"error: {e}; no score recorded", file=sys.stderr)
        return 2
    if args.json:
        json.dump(out, open(args.json, "w"), indent=1)
        print(f"wrote {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
