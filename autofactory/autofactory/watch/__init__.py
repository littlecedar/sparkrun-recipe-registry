"""The headless board watch: evidence, detectors, repairs, and the pass handler."""
# The pass runs evidence -> detectors -> repairs -> handler, in that order, so a repair
# never sees a board the evidence step has not re-read.
