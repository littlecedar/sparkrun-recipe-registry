## What and why

## Mechanism

`file.py:line` — what actually produces the change, and which guard would catch it going wrong.

## Verification

The exact commands you ran and what they printed, one per line. Say where they ran (this
workstation, CI, a GB10 node) and which parts you did not run.

## Risk and rollback

What this could break, and the one-step way back.

## Not covered

What this change deliberately does not fix, and any claim it does not establish.

## Checklist

- [ ] I ran the tests that cover this change (named in Verification), or said there why none apply
- [ ] `uv run python -B tools/push-gate.py` is green, or Verification says why it could not run
- [ ] docs updated if behaviour changed
