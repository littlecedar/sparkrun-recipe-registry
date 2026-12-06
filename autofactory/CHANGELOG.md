# Changelog

All notable changes to autofactory are recorded here. The format follows
Keep a Changelog, and the project follows Semantic Versioning with the pre-1.0
rule: while the version is 0.y.z, MINOR releases may break the public contracts
named in `AGENTS.md`; PATCH releases do not.

## [Unreleased]

## [0.1.0] - 2026-12-06

First versioned release of the live control plane.

### Added

- Two-track work pipeline: the production five-stage flow and the support
  four-state queue, with discovery, fit, pre-production, performance, and
  inclusion handlers.
- Decision, interrupt, and exhaustion gates; node leases and fences; PR-only
  delivery.
- DAG board with source, state, origin, critical path, readiness, and the 7-day
  Shipped view, updated live over SSE.
- Full-parity CLI and JSON REST API over one SQLite state store.
- `autofactory --version`, the package version in `GET /api/status`, and a
  version badge on the board.
