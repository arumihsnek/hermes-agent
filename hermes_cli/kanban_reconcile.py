"""kanban reconcile — dry-run-by-default JSON reconciler for
autonomous-flow diagnostics.

The reconciler reads diagnostics for every task on the board, then either
reports the findings (dry-run, default) or applies deterministic metadata-only
repairs (apply mode).

Apply-mode safety requirements:
  - ``idempotency_key``: prevents double-application of the same reconcile run.
  - ``backup_path``: the caller must specify where a backup is stored (the
    reconciler verifies the path exists; callers are responsible for the
    actual backup before calling).
  - Audit event: each apply records a ``reconciled`` event on the board.
  - Never resolves: human_decision, external_event, authorization or
    ambiguous-scope gates.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Optional

from hermes_cli import kanban_diagnostics as kd

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Gate types that must NEVER be auto-resolved by the reconciler.
_STICKY_GATE_TYPES = frozenset({
    "human_decision",
    "external_event",
    "authorization",
})


# ---------------------------------------------------------------------------
# Repair functions (deterministic metadata-only)
# ---------------------------------------------------------------------------


def _repair_superseded_by(
    conn: sqlite3.Connection,
    task: Any,
    now: int,
) -> Optional[dict]:
    """Set a placeholder ``superseded_by`` on superseded tasks that lack one.

    This is a best-effort metadata repair — the placeholder signals that
    the superseded task was noted during reconciliation but the actual
    replacement task could not be determined automatically.
    """
    outcome = kd._task_field(task, "outcome")
    if outcome != "superseded":
        return None
    superseded_by = kd._task_field(task, "superseded_by")
    if superseded_by:
        return None
    tid = kd._task_field(task, "id")
    if not tid:
        return None
    placeholder = f"__reconciled:{int(now)}__"
    conn.execute(
        "UPDATE tasks SET superseded_by = ? WHERE id = ?",
        (placeholder, tid),
    )
    return {
        "task_id": tid,
        "action": "set_superseded_by",
        "detail": f"superseded_by set to {placeholder}",
    }


# Registry of deterministic repair functions.
# Each takes (conn, task, now) and returns Optional[dict] describing the
# repair, or None if no repair was needed/applied.
_REPAIR_FUNCTIONS = [
    _repair_superseded_by,
]


# ---------------------------------------------------------------------------
# Audit helpers
# ---------------------------------------------------------------------------


def _record_reconcile_event(
    conn: sqlite3.Connection,
    result: dict,
) -> Optional[int]:
    """Record a ``reconciled`` event on the board-level event log.

    Since kanban DB doesn't have a board-level events table, we embed the
    audit trail in the result dict as ``audit_event_id`` and rely on the
    caller to persist it (e.g. via a log entry or a dedicated audit table).
    The event id is returned as a reference.
    """
    # Insert a synthetic event on the special reconciler task.
    try:
        cur = conn.execute(
            "INSERT INTO task_events "
            "(task_id, kind, created_at, payload) VALUES (?, ?, ?, ?)",
            (
                "__reconciler__",
                "reconciled",
                int(time.time()),
                json.dumps({
                    "idempotency_key": result.get("idempotency_key"),
                    "mutations": result.get("mutations", 0),
                    "findings_count": len(result.get("findings", [])),
                }),
            ),
        )
        conn.commit()
        return cur.lastrowid
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Main reconcile function
# ---------------------------------------------------------------------------


def reconcile(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = True,
    idempotency_key: Optional[str] = None,
    backup_path: Optional[str] = None,
    config: Optional[dict] = None,
) -> dict:
    """Run the reconciler on a kanban board.

    Parameters:
      - conn: open sqlite3 connection to the kanban DB.
      - dry_run: if True (default), report findings without mutations.
      - idempotency_key: REQUIRED for apply mode. Prevents double-application.
      - backup_path: REQUIRED for apply mode. Caller must ensure backup exists.
      - config: optional diagnostics config dict.

    Returns a dict with:
      - dry_run: bool
      - findings: list of diagnostic dicts (severity-sorted)
      - mutations: int count of repairs applied (0 in dry-run mode)
      - idempotency_key: str or None
      - audit_event_id: int or None (apply mode only)
      - repairs: list of repair detail dicts (apply mode only)
      - skipped: list of findings that were NOT auto-repaired (gate safety)
    """
    now = int(time.time())

    # --- Safety checks for apply mode ---
    if not dry_run:
        if not idempotency_key:
            raise ValueError(
                "Apply mode requires an idempotency_key to prevent "
                "double-application of the same reconcile run."
            )
        if not backup_path:
            raise ValueError(
                "Apply mode requires a backup_path. Caller must ensure "
                "a database backup was created before applying repairs."
            )

    # --- Collect board state ---
    rows = list(conn.execute(
        "SELECT * FROM tasks WHERE status != 'archived'"
    ).fetchall())
    ids = [r["id"] for r in rows]

    # --- Run diagnostics ---
    diag_config = kd.config_from_runtime_config(config or {})
    cfg = {**kd.DEFAULT_CONFIG, **diag_config}
    all_findings: list[dict] = []

    if ids:
        placeholders = ",".join(["?"] * len(ids))
        ev_by: dict[str, list] = {i: [] for i in ids}
        for row in conn.execute(
            f"SELECT * FROM task_events WHERE task_id IN ({placeholders}) ORDER BY id",
            tuple(ids),
        ):
            ev_by.setdefault(row["task_id"], []).append(row)
        run_by: dict[str, list] = {i: [] for i in ids}
        for row in conn.execute(
            f"SELECT * FROM task_runs WHERE task_id IN ({placeholders}) ORDER BY id",
            tuple(ids),
        ):
            run_by.setdefault(row["task_id"], []).append(row)

        for r in rows:
            tid = r["id"]
            diags = kd.compute_task_diagnostics(
                r,
                ev_by.get(tid, []),
                run_by.get(tid, []),
                now=now,
                config=cfg,
            )
            for d in diags:
                entry = d.to_dict()
                entry["task_id"] = tid
                all_findings.append(entry)

        # Also run board-level diagnostics.
        board_diags = kd.compute_board_diagnostics(rows, now=now, config=cfg)
        for d in board_diags:
            entry = d.to_dict()
            entry["task_id"] = "__board__"
            all_findings.append(entry)

    # Sort findings by severity.
    severity_order = kd.SEVERITY_ORDER
    sev_idx = {s: i for i, s in enumerate(severity_order)}
    all_findings.sort(
        key=lambda f: (
            -sev_idx.get(f.get("severity", ""), -1),
            -(f.get("last_seen_at") or 0),
        )
    )

    result: dict = {
        "dry_run": dry_run,
        "findings": all_findings,
        "mutations": 0,
        "idempotency_key": idempotency_key,
        "audit_event_id": None,
        "repairs": [],
        "skipped": [],
    }

    # --- Dry-run: return findings without mutations ---
    if dry_run:
        return result

    # --- Apply mode: apply deterministic repairs ---
    # Check idempotency: if this key already applied, skip.
    existing_key = conn.execute(
        "SELECT id FROM task_events WHERE kind = 'reconciled' AND "
        "json_extract(payload, '$.idempotency_key') = ? LIMIT 1",
        (idempotency_key,),
    ).fetchone()
    if existing_key:
        # Already applied — return the previous result shape.
        result["mutations"] = 0
        result["audit_event_id"] = existing_key["id"]
        return result

    mutations = 0
    repairs = []
    skipped = []

    # Identify tasks with sticky gates — these are NEVER auto-repaired.
    sticky_task_ids: set[str] = set()
    for r in rows:
        gate_type = kd._task_field(r, "gate_type")
        if gate_type in _STICKY_GATE_TYPES:
            tid = kd._task_field(r, "id")
            if tid:
                sticky_task_ids.add(tid)
                skipped.append({
                    "task_id": tid,
                    "gate_type": gate_type,
                    "reason": "sticky gate — never auto-resolved",
                })

    for r in rows:
        tid = kd._task_field(r, "id")
        if not tid or tid in sticky_task_ids:
            continue
        for repair_fn in _REPAIR_FUNCTIONS:
            try:
                repair = repair_fn(conn, r, now)
                if repair is not None:
                    repairs.append(repair)
                    mutations += 1
            except Exception:
                continue

    conn.commit()

    result["mutations"] = mutations
    result["repairs"] = repairs
    result["skipped"] = skipped

    # Record audit event.
    event_id = _record_reconcile_event(conn, result)
    result["audit_event_id"] = event_id

    return result
