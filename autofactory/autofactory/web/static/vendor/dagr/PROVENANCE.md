# Vendored Dagr dist

`web/static/vendor/dagr/` is the unmodified runtime `dist/` of two npm packages,
checked in so the Web UI stays zero-npm and zero-build. Only the files under
`dagr-layout/dist/` and `dagr-graph/dist/` are vendored: no `package.json`,
source, source maps, README or CHANGELOG.

| Package | Version | Published (UTC) | Tarball | sha256 |
|---|---|---|---|---|
| `@prnt/dagr-layout` | 0.2.0 | 2026-11-17T04:54:16.919Z | <https://registry.npmjs.org/@prnt/dagr-layout/-/dagr-layout-0.2.0.tgz> | `47b18123890ad656f58fad3150be5866a712b4be2fe2e76ea8e6a199c956089c` |
| `@prnt/dagr-graph` | 0.2.0 | 2026-11-17T04:55:07.941Z | <https://registry.npmjs.org/@prnt/dagr-graph/-/dagr-graph-0.2.0.tgz> | `e80dd309faaf0cd33f7da88907742ad4185d46c0f8cb97406d554006d49f8e36` |

Both are MIT licensed; the upstream `LICENSE` files (identical, 1068 bytes,
sha256 `caa1fc51bd21a09ec9a5c7da2f3fe7b40f335492661aa15a60196cfe0114d468`) are
copied here as `LICENSE.dagr-layout` and `LICENSE.dagr-graph`.

## The one local change

`dagr-layout/dist/wire.js` imports `@prnt/dagr-graph`, which does not resolve
from a vendored tree. That single import specifier is rewritten to the sibling
path:

```diff
-import { Graph } from '@prnt/dagr-graph';
+import { Graph } from '../../dagr-graph/dist/index.js';
```

Nothing else differs. There are no remaining `@prnt/` import specifiers; the
other occurrences in the dist are comments.

## Re-vendoring

There is no build step and no package manager here, so upgrades are manual:

1. Download both tarballs and extract `package/dist/` over the matching
   `dagr-layout/dist/` and `dagr-graph/dist/` directories.
2. Re-apply the `wire.js` rewrite above.
3. `cmp` every `.js` file against a fresh extraction: exactly that one diff.
4. Re-run `tests/test_dagr_board.py` and the live page smoke, and update this
   file's versions, publish times, tarball hashes and licence copies.

`layout()` is the only API used (see `web/static/board-dagr.js`); the worker,
engine and React/Explorer packages are not vendored.
