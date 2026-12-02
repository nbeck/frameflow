# Roadmap

FrameFlow should be implemented in milestone order. Each milestone should leave the repository in a working state.

## Milestone 0: Repository Foundation

Status: done.

Scope:

- repository structure
- documentation
- governance
- CI
- Docker scaffolding
- Python tooling
- ADRs
- GitHub setup plan

## Milestone 1: Core Domain and Storage

Scope:

- core domain model
- SQLite schema
- Alembic migrations
- storage path rules
- immutable original file handling
- generated asset records

## Milestone 2: Provider Reconciliation

Scope:

- provider contract
- local folder provider
- sync runs
- reconciliation planning
- add, update, missing upstream, and recovery flows

## Milestone 3: Rotation Engine

Scope:

- display configuration
- rotation policy
- eligibility filters
- scoring
- display history
- explanations

## Milestone 4: DAKboard Delivery

Scope:

- DAKboard-compatible image endpoint
- display tokens
- display diagnostics
- setup guide

## Milestone 5: Operations and Hardening

Scope:

- backup and restore
- repair jobs
- observability
- security hardening
- release process

## Milestone 6: Display Delivery Release (v1.1.0)

Status: shipped (v1.1.0, 2026-06-30).

> Uncertain: the repository has no earlier record of a "Milestone 6". It is described here from the v1.1.0 changelog and git history.

Scope:

- display endpoint (`GET /displays/{display_id}/photo`) with per-display rotation history
- cache-control headers on photo endpoints
- display client architecture ADR (ADR-0010)
- security posture and DAKboard setup guides
- fixes for SQLite thread handling and for the display endpoint repeating one photo

## Milestone 7: Safe Display Outside the Home (v1.2.0)

Status: in progress (GitHub milestone v1.2.0). #110 (lockfile refresh) and #107 (this reconciliation) are still open.

Scope:

- HEIC/HEIF ingest, with skipped files reported in `/status` (#103)
- display-safe JPEGs served from the display endpoint (#104)
- required display and admin tokens (#105, ADR-0011)
- CI on Python 3.14, installs from `uv.lock`, multi-arch Docker build (#106)
- sync identity fixes: duplicate content, renames, in-place edits, swapped paths (#114, #116, #117, ADR-0012)
- test-suite warnings and pre-commit alignment (#113)
- reconciling GitHub and repo state (#107)

Out of scope: cloud or shared-album providers (Milestone 8), explainable rotation, per-display settings, history pruning.

## Milestone 8: Shared-Album Investigation

Status: not started.

> Uncertain: this milestone is named only in the v1.2.0 GitHub milestone description. Its scope below is a placeholder, not a plan.

Scope:

- investigate cloud or shared-album providers (no provider chosen)
- decide whether a new provider fits the `FileProvider` protocol or needs a different contract
- record the outcome in an ADR before any implementation

Related backlog from Milestone 5 that is still open: tested restore (#130), repair jobs (#131), richer diagnostics (#132).

## Future directions

- additional provider plugins
- richer metadata analysis
- web admin UI
- multi-display coordination
- advanced rotation policies
- Home Assistant integration
