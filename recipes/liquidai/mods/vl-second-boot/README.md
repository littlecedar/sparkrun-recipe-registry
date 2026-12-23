# `vl-second-boot`

Lane-local instrument for `zz-liquidai-lfm3-vl-2b-llamacpp`. It is a temporary
instrument for the arm's second confirming boot; remove the recipe hook and this
mod when the arm is promoted or retired.

`run.sh` is only a pre-launch guard. After readiness, the recipe's
`post_commands` hook runs `post.sh` on sparkrun's control machine. That script
finds the serving container by its staged recipe label, copies the engine log,
and runs `probe.py` against the image and no-image forms of the same prompt.
The probe uses the synthetic solid-colour fixture and a 512-token answer budget.

The hook runs on the factory head and uses its SSH access to copy the engine log
from the serving container. It records the staged recipe path, task/cluster id,
container name, model revision, and image reference in the JSON receipt.

The receipt contains `vl.json`, `serve.log`, and `probe.log` under the staged
`outputs/vl-second-boot/` directory, which the factory harvests with the boot.
It also copies those files to
`$HOME/benchmarks/tp12-<date>/zz-liquidai-lfm3-vl-2b-llamacpp/` when that home is
available on the control machine. `vl.json` records image and text cells, image
token cost, resident-size evidence, the no-image control reply, and an explicit
comparison with the 2026-11-07 baseline.

A non-blank reply is acceptance that the request was served, not proof of image
understanding. The JSON leaves the promotion-versus-retirement decision pending
for the next authoring turn; it does not claim that a second boot has passed.
