"""The registry's out-of-tree plugins as one source-copy package.

``sparkrun plugins add`` copies this directory into its plugin store and imports
it as ``sparkrun_recipe_registry_plugins`` (``plugin.toml`` at the repo root);
the editable route installs the same modules by ``sparkrun.plugins`` entry point
(``plugins/pyproject.toml``) instead. Both routes register through the same
class discovery, so the classes are re-exported here for the source copy.
"""

SPARKRUN_PLUGIN_API_VERSION = 1

from .aneda_runtime import AnedaRuntime as AnedaRuntime
from .flare_glp_runtime import FlareGlpDockerExecutor as FlareGlpDockerExecutor
from .flare_glp_runtime import FlareGlpRuntime as FlareGlpRuntime
from .flare_glp_runtime import register as register
from .pooling_bench_framework import PoolingBenchFramework as PoolingBenchFramework
