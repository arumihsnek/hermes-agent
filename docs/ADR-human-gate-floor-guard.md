# ADR: Human Gate Floor Guard — Prevent conductor from collapsing board to 0/0

Status: Accepted
Branch: dogfood/floor-guard-G11 (isolated candidate; no live dispatch activation)

## Context

Across G7-G10 the conductor (`kanban-coordinator`) blocked on a legitimate
Human Gate (`needs_input` on a side-effect gate card) without leaving a safe
successor READY/RUNNING. The board collapsed to `RUNNING=0, READY=0` while
unresolved transition lanes remained (`todo/blocked/review/triage`), leaving
no dispatchable work — a silent work-conservation failure. A prior incident
(HP-G3 `t_fe9235bd`/`t_7285957f`) also showed worker self-report diverging
from canonical DB state.

Requirements addressed:

- Distinguish intentional side-effect gate blocking (gate card itself locked
  in `blocked/needs_input` — correct, fail-closed) from global-board
  idleness (0 RUNNING + 0 READY with unresolved work).
- Preserve fail-closed Human Gates (no bypass, no synthetic YES, one-shot).
- Keep safe read-only/review/test/hygiene work runnable.
- Require conductor self-succession before terminal/block when unresolved
  work remains.
- Verify from canonical DB state, not worker self-report.
- Add regression tests for gate-wait, consumed-gate lifecycle, stale
  snapshots, and the 0/0 floor guard.

## Decision

Introduce a board floor guard scoped narrowly to the conductor:

- Helpers in `hermes_cli/kanban_db.py`:
  `_board_runnable_counts`, `_has_unresolved_work`, `_would_collapse_to_idle`,
  `_conductor_needs_successor`, `check_conductor_floor_guard`,
  `_emit_floor_guard_event`, `FloorGuardWouldCollapseError`, and
  `DispatchResult.floor_guard_deferred` (telemetry).
- Guard logic: `conductor AND would_collapse_to_idle AND no canonical
  successor READY/RUNNING (created_cards is consulted but must also be
  canonically READY/RUNNING)` → refuse.
- Enforcement at `complete_task` (fail-closed before hallucination checks)
  and at `block_task` for `needs_input/capability/transient` (and untyped)
  kinds. `dependency` is exempt (already routes to `todo` and recomputes).
  On refusal, emit `floor_guard_triggered` and raise `FloorGuardWouldCollapseError`
  (a `ValueError` so existing `except ValueError` surfaces map it to
  tool_error/CLI stderr without mutation).
- Surfaces in `tools/kanban_tools.py` (`kanban_complete`, `kanban_block`) and
  in `hermes_cli/kanban.py` CLI verbs map the error to actionable user-facing
  diagnostics.
- No schema migration, no gateway restart, no secret handling.

## Alternatives considered

- Status-quo (conductor blocks, board idles) — rejected, reproduces G7-G10.
- Dispatcher auto-creates hygiene successor — rejected, infra must not
  silently mutate domain state.
- Cron auto-unblocks conductors — rejected, would bypass fail-closed gates.
- Warning-only health signal — rejected, non-enforced signal reproduces
  the same outage.

## Consequences

- Conductors cannot park on a Human Gate while leaving 0 RUNNING/0 READY
  and unresolved work without first creating a viable successor or staying
  RUNNING with a heartbeat until the gate is answered.
- Gate cards themselves are unaffected (assignee is not `kanban-coordinator`),
  preserving one-shot fail-closed consumption semantics.
- Fix is reversible: revert one commit; board returns to pre-guard behavior;
  `floor_guard_triggered` events remain as audit history.

## Rollout / Verification / Rollback

- Candidate branch `dogfood/floor-guard-G11`; patch artifact at
  `candidate/floor-guard.patch` in the kanban workspace.
- Tests: `tests/hermes_cli/test_kanban_human_gate_floor_guard.py` — 10
  scenarios (gate-wait block/complete refused, gate card allowed, successor
  allows, complete with `created_cards` successor, freeze allows,
  consumed-gate+executor lifecycle, stale snapshot canonicality, phantom
  created_cards cannot bypass, dispatcher-count agreement). Verified:
  10 passed isolated; also `test_kanban_db` + `test_kanban_block_kinds` +
  `test_kanban_memory_guard` + `test_kanban_host_cap` still pass.
- Syntax gate: `python -m py_compile hermes_cli/kanban_db.py tools/kanban_tools.py hermes_cli/kanban.py` — PASS.
- Migration: none (additive helpers). Rollback: revert commit.

## Rebuild / replay

The guard derives its decision from current canonical counts; replaying no
event log is needed — restoring `kanban.db` and re-evaluating yields the
same result.

## Open items

- Consider extending `FloorGuardWouldCollapseError` to a typed CLI exit code
  if orchestration wants machine-readable triage. Current surface is
  ValueError/tool_error + event — sufficient for G11.
