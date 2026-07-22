# ForgeClaw public update rev — 2026-07-22

Target tag: `v0.1.0-alpha.6`

## Purpose

This rev turns the active local ForgeClaw dev tree into a bounded public update over the older public `alpha.5` snapshot.

It does not try to make GitHub and local identical. It chooses the local tree as source of truth and defines the exact push surface.

## Included in this rev

- version bump from `0.1.0a4` to `0.1.0a6`
- README and `PUBLIC_README` public-label refresh
- release checklist refresh for the `alpha.6` push
- release-audit label refresh for the `alpha.6` push
- exact reconciliation record:
  - `docs/FORGECLAW_RECONCILIATION_REPORT_2026-07-22.md`
  - `docs/FORGECLAW_PUBLIC_UPDATE_REV_2026-07-22.md`
- previously reconciled `vm_capability` subsystem retained in local:
  - `src/forgeclaw/vm_capability.py`
  - `tests/test_forgeclaw_vm_capability.py`
  - `benchmarks/vm_capability_cases.json`
  - `tools/forgeclaw_vm_capability_campaign.py`

## Explicitly carried forward from local

- nightly runner surface
- policy fuzz coverage
- loop characterization coverage
- local draft workflow benchmark lane
- OCR-heavy and OCR97 local lane behavior already present in the local tree
- local runtime behavior that blocks captcha flows for human review

## Explicitly excluded from this rev

The following GitHub-only files are excluded until separately reviewed:

- `src/forgeclaw/captcha_solver.py`
- `src/forgeclaw/claude_continue_watch.py`
- `src/forgeclaw/combustion_grade.py`
- `src/forgeclaw/scheduler.py`

Reason: they are not part of the active local dev tree, and reintroducing them would mix two divergent lineages in one release without bounded owner review.

## Verification target

Expected local verification before push:

- `py -3 -m pytest tests -o addopts='' -q`
- `py -3 tools\forgeclaw_public_release_audit.py`

Expected baseline from current comparison:

- local tests: `72 passed`
- GitHub snapshot tests: `42 passed`

## Owner decision after this rev

If this rev is accepted, the next push should be made from the local ForgeClaw tree as `alpha.6`, not from the older GitHub snapshot.
