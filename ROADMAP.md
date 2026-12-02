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

Status: done. Shipped in v1.0.0.

Scope:

- core domain model
- SQLite schema
- Alembic migrations
- storage path rules
- immutable original file handling
- generated asset records

## Milestone 2: Provider Reconciliation

Status: done. Shipped in v1.0.0.

Scope:

- provider contract
- local folder provider
- sync runs
- reconciliation planning
- add, update, missing upstream, and recovery flows

## Milestone 3: Rotation Engine

Status: done. Shipped in v1.0.0 (least-recently-displayed rotation; the explanation, scoring and display configuration items in the scope below were not delivered).

Scope:

- display configuration
- rotation policy
- eligibility filters
- scoring
- display history
- explanations

## Milestone 4: DAKboard Delivery

Status: done. The display endpoint and setup guide shipped in v1.1.0; display tokens are in v1.2.0 (unreleased).

Scope:

- DAKboard-compatible image endpoint
- display tokens
- display diagnostics
- setup guide

## Milestone 5: Operations and Hardening

Status: shipped in v1.0.0. Gaps not delivered moved to backlog: tested restore (#130), repair jobs (#131), richer diagnostics (#132).

Scope:

- backup and restore
- repair jobs
- observability
- security hardening
- release process

## Milestone 6: Display Delivery Release (v1.1.0)

Status: shipped (v1.1.0, 2026-06-30).

Scope:

- display endpoint (`GET /displays/{display_id}/photo`) with per-display rotation history
- cache-control headers on photo endpoints
- display client architecture ADR (ADR-0010)
- security posture and DAKboard setup guides
- fixes for SQLite thread handling and for the display endpoint repeating one photo

## Milestone 7: Safe Display Outside the Home (v1.2.0)

Status: in progress (GitHub milestone v1.2.0). Remaining: #110 (verify the next Dependabot uv PR is lockfile-only).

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

> Uncertain: named in #107; scope below is a placeholder, not a plan.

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
