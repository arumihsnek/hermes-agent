#!/usr/bin/env python3
"""migrate_kanban_flow_contracts — rollback-safe idempotent migration tooling.

Generates dry-run JSON classification reports for existing kanban boards.
Classifies specific tasks into migration categories without auto-resolving
anything. Designed to be run against DB copies.

Usage:
    python scripts/migrate_kanban_flow_contracts.py \\
        --board miniapp [--board profile-factory] \\
        --db-path /tmp/copy.db [--dry-run] [--json]

    python scripts/migrate_kanban_flow_contracts.py \\
        --all-boards --dry-run --json
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Classification categories (durable taxonomy — the plan defines these)
# ---------------------------------------------------------------------------

CLASSIFICATION_CATEGORIES = {
    # miniapp
    "live_test_contamination": {
        "description": "Task created by test/smoke tooling, not genuine work. "
                       "Needs replacement links before archive or cleanup.",
        "auto_resolvable_default": False,
        "severity_default": "warning",
    },
    "invalid_workspace": {
        "description": "Task has a workspace_kind or workspace_path that cannot "
                       "resolve (relative path, missing repo, bad format). "
                       "Requires explicit absolute repo root or supersede.",
        "auto_resolvable_default": False,
        "severity_default": "error",
    },
    "duplicate_dag": {
        "description": "Multiple active roots cover overlapping scope. "
                       "One DAG should be canonical; others linked via replace_by.",
        "auto_resolvable_default": False,
        "severity_default": "warning",
    },
    "peer_review_conversion": {
        "description": "Peer-review card without artifact-versioned workflow. "
                       "Convert to artifact_generation-based review cycle.",
        "auto_resolvable_default": False,
        "severity_default": "info",
    },
    "human_gate_preserve": {
        "description": "Human or external-authorization gate. Must be preserved "
                       "as typed gate (human_decision/external_event) and NEVER "
                       "auto-resolved.",
        "auto_resolvable_default": False,
        "severity_default": "info",
    },
    # profile-factory
    "outcome_gated_wait": {
        "description": "Blocked task with repeated dependency_wait runs. "
                       "Convert to outcome-gated wait on required_outcome (e.g. ACCEPT).",
        "auto_resolvable_default": False,
        "severity_default": "warning",
    },
    "needs_changes_remediation": {
        "description": "Done reviewer with NEEDS_CHANGES verdict. "
                       "Route to one correction/re-review cycle.",
        "auto_resolvable_default": False,
        "severity_default": "warning",
    },
    "skill_preflight_repair": {
        "description": "Task that failed preflight due to missing/disabled skills "
                       "on assigned profile. Repair exact profile skill registry.",
        "auto_resolvable_default": False,
        "severity_default": "error",
    },
    # wilson-proposals
    "artifact_generation_conversion": {
        "description": "Review chain needing artifact-generation tracking. "
                       "Convert to generation-keyed review with replaced_by links.",
        "auto_resolvable_default": False,
        "severity_default": "info",
    },
    "capability_contract": {
        "description": "Blocked due to missing capability contract (profile/skill/"
                       "workspace mismatch at creation time). Requires explicit "
                       "contract or supersede.",
        "auto_resolvable_default": False,
        "severity_default": "error",
    },
    # Generic
    "superseded_no_replaced_by": {
        "description": "Archived/superseded task missing replaced_by link.",
        "auto_resolvable_default": True,
        "severity_default": "warning",
    },
}


def _category_info(category: str) -> dict:
    """Return category metadata or a generic fallback."""
    info = CLASSIFICATION_CATEGORIES.get(category)
    if info is not None:
        return info
    return {
        "description": "",
        "auto_resolvable_default": False,
        "severity_default": "info",
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _task_field(task, name: str, default=None):
    """Read a field from a sqlite3.Row or dict."""
    if task is None:
        return default
    try:
        if hasattr(task, "keys") and name in task.keys():
            return task[name]
    except Exception:
        pass
    if isinstance(task, dict):
        return task.get(name, default)
    return default


def _parse_payload(ev) -> dict:
    """Parse event payload from dict or JSON string."""
    p = _task_field(ev, "payload", None)
    if p is None:
        return {}
    if isinstance(p, dict):
        return p
    if isinstance(p, str):
        try:
            return json.loads(p) or {}
        except Exception:
            return {}
    return {}


def _get_verdict_from_runs(runs: list) -> Optional[str]:
    """Extract the verdict (ACCEPT/NEEDS_CHANGES/etc) from task run metadata."""
    for run in reversed(runs):
        meta_str = _task_field(run, "metadata") or ""
        if not meta_str:
            continue
        try:
            meta = json.loads(meta_str) if isinstance(meta_str, str) else meta_str
            verdict = meta.get("verdict")
            if verdict:
                return verdict
        except (json.JSONDecodeError, TypeError):
            continue
    return None


# ---------------------------------------------------------------------------
# Classification rules (per board)
# ---------------------------------------------------------------------------


def _classify_miniapp(conn: sqlite3.Connection, now: int) -> list[dict]:
    """Classify tasks on the miniapp board."""
    classifications: list[dict] = []
    rows = list(conn.execute("SELECT * FROM tasks").fetchall())

    # Build parent→children map from task_links
    link_rows = list(conn.execute("SELECT * FROM task_links").fetchall())
    children_of: dict[str, list[str]] = {}
    for lr in link_rows:
        parent = lr["parent_id"]
        child = lr["child_id"]
        children_of.setdefault(parent, []).append(child)

    parents_of: dict[str, list[str]] = {}
    for lr in link_rows:
        parent = lr["parent_id"]
        child = lr["child_id"]
        parents_of.setdefault(child, []).append(parent)

    # --- Load runs for verdict extraction ---
    all_tids = [r["id"] for r in rows]
    runs_by: dict[str, list] = {}
    if all_tids:
        placeholders = ",".join(["?"] * len(all_tids))
        for run_row in conn.execute(
            f"SELECT * FROM task_runs WHERE task_id IN ({placeholders}) ORDER BY id",
            tuple(all_tids),
        ):
            runs_by.setdefault(run_row["task_id"], []).append(run_row)

    # --- Rule 1: Live-test contamination ---
    # Look for: created_by in (kanban.auto_reviewer, auto-decomposer, user, ubuntu)
    # AND status=archived AND block_kind=needs_input
    for row in rows:
        tid = row["id"]
        created_by = _task_field(row, "created_by") or ""
        status = _task_field(row, "status") or ""
        block_kind = _task_field(row, "block_kind") or ""
        assignee = _task_field(row, "assignee") or ""

        # Auto-reviewer cards are always live-test contamination
        if created_by == "kanban.auto_reviewer" and status == "archived":
            classifications.append({
                "task_id": tid,
                "category": "live_test_contamination",
                "severity": "warning",
                "detail": f"Auto-reviewer card (assignee={assignee}) — "
                          f"created by kanban.auto_reviewer, status=archived. "
                          f"Likely smoke-test or auto-review contamination.",
                "suggested_action": "Link replacements before archive; convert to artifact-versioned workflow.",
                "auto_resolvable": False,
                "related_tasks": parents_of.get(tid, []),
            })

        # Created by user/ubuntu with needs_input and archived — ambiguous
        # if it has auto-decomposer children it's contamination
        if created_by in ("ubuntu", "user", "auto-decomposer") and \
           status == "archived" and block_kind == "needs_input":
            children = children_of.get(tid, [])
            # Check if parent chain leads through contamination
            classifications.append({
                "task_id": tid,
                "category": "live_test_contamination",
                "severity": "info",
                "detail": f"Archived task (assignee={assignee}) with "
                          f"block_kind=needs_input, created_by={created_by}. "
                          f"May be test contamination or human gate.",
                "suggested_action": "Inspect parent chain and either mark as contamination "
                                    "or convert to typed human gate.",
                "auto_resolvable": False,
                "related_tasks": parents_of.get(tid, []) + children,
            })

    # --- Rule 2: Invalid workspace (dwDf and similar) ---
    for row in rows:
        ws_kind = _task_field(row, "workspace_kind") or ""
        ws_path = _task_field(row, "workspace_path") or ""
        tid = row["id"]
        status = _task_field(row, "status") or ""

        if ws_kind == "worktree" and ws_path and not ws_path.startswith("/"):
            # Relative paths that are not valid repo roots
            classifications.append({
                "task_id": tid,
                "category": "invalid_workspace",
                "severity": "error",
                "detail": f"Invalid workspace_path='{ws_path}' for "
                          f"workspace_kind=worktree (status={status}). "
                          f"Relative path cannot resolve to a git worktree.",
                "suggested_action": "Replace with valid absolute repo root or "
                                    "supersede by valid scratch DAG.",
                "auto_resolvable": False,
                "related_tasks": [],
            })

    # --- Rule 3: Duplicate DAG (overlapping "finish the plan") ---
    # Look for dashboard-created archived tasks with "plan" + "terminar" / "soluciona" / "bloqueo"
    plan_roots = []
    for row in rows:
        title = (_task_field(row, "title") or "").lower()
        created_by = _task_field(row, "created_by") or ""
        status = _task_field(row, "status") or ""
        tid = row["id"]

        if created_by == "dashboard" and status in ("archived", "done", "blocked"):
            # Spanish "finish the plan" and "solve blockers" patterns
            plan_words = ["plan", "bloqueo", "terminar", "soluciona", "revisa"]
            # Also English patterns
            eng_words = ["blocker", "finish", "solve", "resolve", "fix"]
            title_lower = title.lower()
            has_plan = any(w in title_lower for w in plan_words)
            has_eng = any(w in title_lower for w in eng_words)
            if has_plan or has_eng:
                plan_roots.append((tid, title, status, created_by))

    if len(plan_roots) >= 2:
        # Multiple overlapping roots — classify as duplicate DAG
        dag_ids = [pr[0] for pr in plan_roots]
        for pr in plan_roots:
            tid, title, status, cb = pr
            classifications.append({
                "task_id": tid,
                "category": "duplicate_dag",
                "severity": "warning",
                "detail": f"Potential duplicate DAG root: '{title[:60]}' "
                          f"(status={status}). {len(plan_roots)} similar "
                          f"dashboard-created roots detected.",
                "suggested_action": "Select canonical root and add replaced_by "
                                    "links from duplicates.",
                "auto_resolvable": False,
                "related_tasks": [d for d in dag_ids if d != tid],
            })

    # --- Rule 4: Peer-review conversion (done non-ACCEPT) ---
    for row in rows:
        tid = row["id"]
        assignee = _task_field(row, "assignee") or ""
        status = _task_field(row, "status") or ""
        if assignee == "reviewer" and status == "done":
            verdict = _get_verdict_from_runs(runs_by.get(tid, []))
            if verdict and verdict != "ACCEPT":
                classifications.append({
                    "task_id": tid,
                    "category": "peer_review_conversion",
                    "severity": "info",
                    "detail": f"Done reviewer card with verdict={verdict}. "
                              f"Needs artifact-versioned workflow conversion.",
                    "suggested_action": f"Convert to artifact_generation-keyed review; "
                                        f"route {verdict} to correction/re-review.",
                    "auto_resolvable": False,
                    "related_tasks": parents_of.get(tid, []),
                })

    # --- Rule 5: Human/authorization gate ---
    for row in rows:
        tid = row["id"]
        assignee = _task_field(row, "assignee") or ""
        status = _task_field(row, "status") or ""
        block_kind = _task_field(row, "block_kind") or ""
        created_by = _task_field(row, "created_by") or ""

        is_human = (
            assignee in ("operator",) and
            block_kind == "needs_input" and
            created_by not in ("auto-decomposer", "kanban.auto_reviewer")
        )
        if is_human and status in ("archived", "blocked"):
            classifications.append({
                "task_id": tid,
                "category": "human_gate_preserve",
                "severity": "info",
                "detail": f"Human or authorization gate (assignee={assignee}, "
                          f"block_kind={block_kind}). Must be typed as "
                          f"human_decision or external_event gate.",
                "suggested_action": "Preserve as typed gate; never auto-resolve.",
                "auto_resolvable": False,
                "related_tasks": [],
            })

    return classifications


def _classify_profile_factory(conn: sqlite3.Connection, now: int) -> list[dict]:
    """Classify tasks on the profile-factory board."""
    classifications: list[dict] = []
    rows = list(conn.execute("SELECT * FROM tasks").fetchall())

    all_tids = [r["id"] for r in rows]
    runs_by: dict[str, list] = {}
    if all_tids:
        placeholders = ",".join(["?"] * len(all_tids))
        for run_row in conn.execute(
            f"SELECT * FROM task_runs WHERE task_id IN ({placeholders}) ORDER BY id",
            tuple(all_tids),
        ):
            runs_by.setdefault(run_row["task_id"], []).append(run_row)

    # --- Rule 1: Outcome-gated wait (t_31819865 pattern) ---
    for row in rows:
        tid = row["id"]
        status = _task_field(row, "status") or ""
        block_kind = _task_field(row, "block_kind") or ""
        assignee = _task_field(row, "assignee") or ""

        if status == "blocked" and block_kind == "needs_input":
            runs = runs_by.get(tid, [])
            # Check for repeated dependency_wait runs
            wait_runs = [
                r for r in runs
                if "dependency_wait" in (_task_field(r, "summary") or "").lower()
            ]
            if len(wait_runs) >= 2 or (len(runs) >= 2 and lead_wait(runs)):
                classifications.append({
                    "task_id": tid,
                    "category": "outcome_gated_wait",
                    "severity": "warning",
                    "detail": f"Blocked task (assignee={assignee}) with "
                              f"{len(runs)} runs, including {len(wait_runs)} "
                              f"dependency_wait. Needs outcome-gated wait "
                              f"on required_outcome (ACCEPT).",
                    "suggested_action": "Convert block_kind to dependency gate "
                                        "with required_outcomes=['accept']. "
                                        f"Retain {len(runs)} historical runs as evidence.",
                    "auto_resolvable": False,
                    "related_tasks": [],
                })

    # --- Rule 2: Needs-changes remediation (t_8145bfd6 pattern) ---
    for row in rows:
        tid = row["id"]
        assignee = _task_field(row, "assignee") or ""
        status = _task_field(row, "status") or ""

        if assignee == "reviewer" and status == "done":
            verdict = _get_verdict_from_runs(runs_by.get(tid, []))
            if verdict == "NEEDS_CHANGES":
                classifications.append({
                    "task_id": tid,
                    "category": "needs_changes_remediation",
                    "severity": "warning",
                    "detail": f"Done reviewer card with NEEDS_CHANGES verdict. "
                              f"Must route to one correction and re-review cycle.",
                    "suggested_action": "Create correction card for producer; "
                                        "integration stays asleep until ACCEPT.",
                    "auto_resolvable": False,
                    "related_tasks": [],
                })

    # --- Rule 3: Skill preflight repair (PRELOAD_MISMATCH runs) ---
    for row in rows:
        tid = row["id"]
        runs = runs_by.get(tid, [])
        for run in runs:
            summary = _task_field(run, "summary") or ""
            if "PRELOAD_MISMATCH" in summary or "preload_mismatch" in summary.lower():
                classifications.append({
                    "task_id": tid,
                    "category": "skill_preflight_repair",
                    "severity": "error",
                    "detail": f"Task with PRELOAD_MISMATCH run. Skills on "
                              f"assigned profile are missing or disabled.",
                    "suggested_action": "Repair exact profile skill registry; "
                                        "validate before ready.",
                    "auto_resolvable": False,
                    "related_tasks": [],
                })
                break  # One classification per task

    return classifications


def lead_wait(runs: list) -> bool:
    """Check if the latest runs show a waiting pattern."""
    if not runs:
        return False
    # Check if most recent runs are all blocked outcomes
    blocked_runs = [r for r in runs[-5:] if _task_field(r, "outcome") == "blocked"]
    return len(blocked_runs) >= 2


def _classify_wilson_proposals(conn: sqlite3.Connection, now: int) -> list[dict]:
    """Classify tasks on the wilson-proposals board."""
    classifications: list[dict] = []
    rows = list(conn.execute("SELECT * FROM tasks").fetchall())

    # Build link maps
    link_rows = list(conn.execute("SELECT * FROM task_links").fetchall())
    parents_of: dict[str, list[str]] = {}
    children_of: dict[str, list[str]] = {}
    for lr in link_rows:
        p = lr["parent_id"]
        c = lr["child_id"]
        parents_of.setdefault(c, []).append(p)
        children_of.setdefault(p, []).append(c)

    all_tids = [r["id"] for r in rows]
    runs_by: dict[str, list] = {}
    if all_tids:
        placeholders = ",".join(["?"] * len(all_tids))
        for run_row in conn.execute(
            f"SELECT * FROM task_runs WHERE task_id IN ({placeholders}) ORDER BY id",
            tuple(all_tids),
        ):
            runs_by.setdefault(run_row["task_id"], []).append(run_row)

    # --- Rule 1: Human gate preserve (t_22ea866b pattern) ---
    for row in rows:
        tid = row["id"]
        assignee = _task_field(row, "assignee") or ""
        status = _task_field(row, "status") or ""
        block_kind = _task_field(row, "block_kind") or ""
        created_by = _task_field(row, "created_by") or ""

        is_human = (
            assignee in ("operator",) and
            status == "blocked" and
            block_kind == "needs_input"
        )
        h_ambiguous = (
            assignee in ("default",) and
            status == "blocked" and
            block_kind == "needs_input" and
            "Julio" in created_by
        )
        if is_human or h_ambiguous:
            classifications.append({
                "task_id": tid,
                "category": "human_gate_preserve",
                "severity": "info" if is_human else "warning",
                "detail": f"Human/external gate (assignee={assignee}, "
                          f"block_kind={block_kind}). Must be typed as "
                          f"human_decision or external_event. "
                          f"{'Preserve as-is.' if is_human else 'Ambiguous — likely human gate.'}",
                "suggested_action": f"Preserve as typed gate; never auto-resolve. "
                                    f"Set gate_type={'human_decision' if is_human else 'external_event'}.",
                "auto_resolvable": False,
                "related_tasks": [],
            })

    # --- Rule 2: Artifact generation conversion (review chains) ---
    for row in rows:
        tid = row["id"]
        assignee = _task_field(row, "assignee") or ""
        status = _task_field(row, "status") or ""
        block_kind = _task_field(row, "block_kind") or ""
        created_by = _task_field(row, "created_by") or ""

        # Identify review chain endpoints: blocked tasks with needs_input
        # that have reviewer children
        children = children_of.get(tid, [])
        has_reviewer_child = False
        reviewer_child_ids = []
        for cid in children:
            crows = [r for r in rows if r["id"] == cid]
            for cr in crows:
                if _task_field(cr, "assignee") == "reviewer":
                    has_reviewer_child = True
                    reviewer_child_ids.append(cid)

        if has_reviewer_child and status in ("blocked", "archived"):
            classifications.append({
                "task_id": tid,
                "category": "artifact_generation_conversion",
                "severity": "info",
                "detail": f"Review chain endpoint (assignee={assignee}, "
                          f"status={status}) with reviewer children "
                          f"{reviewer_child_ids}. Needs artifact_generation "
                          f"tracking.",
                "suggested_action": "Convert to artifact_generation-keyed review; "
                                    "mark obsolete decompositions with replaced_by.",
                "auto_resolvable": False,
                "related_tasks": reviewer_child_ids,
            })

        # Also check if task is a reviewer child that itself is archived/blocked
        # — obsolete decomposition
        if created_by == "auto-decomposer" and status == "archived":
            classifications.append({
                "task_id": tid,
                "category": "artifact_generation_conversion",
                "severity": "info",
                "detail": f"Obsolete decomposition (assignee={assignee}, "
                          f"status=archived, created_by=auto-decomposer). "
                          f"Should be linked with replaced_by.",
                "suggested_action": "Mark with replaced_by pointing to current active DAG.",
                "auto_resolvable": True,
                "related_tasks": parents_of.get(tid, []),
            })

    # --- Rule 3: Capability contract (t_36f3c591 pattern) ---
    for row in rows:
        tid = row["id"]
        assignee = _task_field(row, "assignee") or ""
        status = _task_field(row, "status") or ""
        block_kind = _task_field(row, "block_kind") or ""

        if assignee == "software-architect" and status == "blocked":
            classifications.append({
                "task_id": tid,
                "category": "capability_contract",
                "severity": "error",
                "detail": f"Blocked software-architect task. Profile requires "
                          f"clean-architecture and system-design skills, but "
                          f"decomposer may not have provided them at creation time.",
                "suggested_action": "Validate skills/capabilities at creation time; "
                                    "set required_card_fields in profile manifest. "
                                    "Do NOT unblock until contract is satisfied.",
                "auto_resolvable": False,
                "related_tasks": [],
            })

    return classifications


# ---------------------------------------------------------------------------
# Main classification entry point
# ---------------------------------------------------------------------------


def classify_board_tasks(
    conn: sqlite3.Connection,
    board_name: str,
) -> dict:
    """Classify tasks on a board into migration categories.

    Args:
        conn: Open sqlite3 connection to the board DB.
        board_name: Short board name (miniapp, profile-factory, etc.)

    Returns:
        dict with:
          - board_name: str
          - classifications: list[dict]
          - stats: dict with totals
          - dry_run: True (always — this is read-only classification)
    """
    now = int(time.time())

    # Run board-specific classification
    if board_name == "miniapp":
        classifications = _classify_miniapp(conn, now)
    elif board_name == "profile-factory":
        classifications = _classify_profile_factory(conn, now)
    elif board_name == "wilson-proposals":
        classifications = _classify_wilson_proposals(conn, now)
    else:
        # Generic — run all classifiers
        classifications = []
        for classifier in [_classify_miniapp, _classify_profile_factory, _classify_wilson_proposals]:
            classifications.extend(classifier(conn, now))

    # De-duplicate: if a task has multiple classifications, keep only the
    # highest-severity one per unique category.
    seen: set[tuple[str, str]] = set()
    deduped: list[dict] = []
    for c in classifications:
        key = (c["task_id"], c["category"])
        if key not in seen:
            seen.add(key)
            deduped.append(c)
        else:
            # Keep the higher-severity version
            sev_order = {"info": 0, "warning": 1, "error": 2, "critical": 3}
            existing_idx = next(
                i for i, d in enumerate(deduped)
                if d["task_id"] == c["task_id"] and d["category"] == c["category"]
            )
            if sev_order.get(c.get("severity", "info"), 0) > \
               sev_order.get(deduped[existing_idx].get("severity", "info"), 0):
                deduped[existing_idx] = c

    # Build stats
    category_counts: dict[str, int] = {}
    for c in deduped:
        cat = c["category"]
        category_counts[cat] = category_counts.get(cat, 0) + 1

    auto_resolvable_count = sum(1 for c in deduped if c.get("auto_resolvable"))
    ambiguous_count = sum(1 for c in deduped if not c.get("auto_resolvable"))

    stats = {
        "total_classifications": len(deduped),
        "by_category": category_counts,
        "auto_resolvable": auto_resolvable_count,
        "ambiguous": ambiguous_count,
        "board_name": board_name,
    }

    return {
        "board_name": board_name,
        "classifications": deduped,
        "stats": stats,
        "dry_run": True,
    }


# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------


def generate_dry_run_report(
    board_name: str,
    db_path: str,
    classifications: list[dict],
    stats: dict,
    db_checksum: Any = None,
) -> dict:
    """Wrap classification results into a complete dry-run report.

    The report is always JSON-serializable and contains everything needed
    for human review before migration apply.
    """
    import hashlib

    # Compute checksum if not provided
    if db_checksum is None and db_path and db_path != ":memory:":
        try:
            with open(db_path, "rb") as f:
                db_checksum = hashlib.sha256(f.read()).hexdigest()[:16]
        except (OSError, IOError):
            db_checksum = None

    report = {
        "migration_version": 1,
        "board": board_name,
        "db_path": db_path,
        "db_checksum": db_checksum,
        "dry_run": True,
        "generated_at": int(time.time()),
        "total_tasks_classified": len(classifications),
        "by_category": stats.get("by_category", {}),
        "auto_resolvable_count": stats.get("auto_resolvable", 0),
        "ambiguous_count": stats.get("ambiguous", 0),
        "classifications": classifications,
    }

    return report


# ---------------------------------------------------------------------------
# Verification: run twice, assert zero changes
# ---------------------------------------------------------------------------


def verify_idempotent(
    conn: sqlite3.Connection,
    board_name: str,
) -> dict:
    """Run classification twice and verify zero second-run changes.

    Returns a verification dict:
      - passed: True if idempotent
      - run1_stats: stats from first run
      - run2_stats: stats from second run
      - diff_added: list of (task_id, category) present in run2 but not run1
      - diff_removed: list of (task_id, category) present in run1 but not run2
    """
    r1 = classify_board_tasks(conn, board_name)
    r2 = classify_board_tasks(conn, board_name)

    c1 = {(c.get("task_id", ""), c.get("category", ""))
          for c in r1.get("classifications", [])}
    c2 = {(c.get("task_id", ""), c.get("category", ""))
          for c in r2.get("classifications", [])}

    added = c2 - c1
    removed = c1 - c2

    return {
        "passed": len(added) == 0 and len(removed) == 0,
        "run1_stats": r1.get("stats", {}),
        "run2_stats": r2.get("stats", {}),
        "run1_count": len(c1),
        "run2_count": len(c2),
        "diff_added": sorted(added),
        "diff_removed": sorted(removed),
    }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def _get_boards_root() -> Path:
    """Resolve the kanban boards directory.

    Tries in order:
    1. KANBAN_BOARDS_ROOT env var (explicit override)
    2. The real user home's .hermes/kanban/boards (skips profile-scoped HOME)
    3. KANBAN_HOME env / hermes home / '.hermes' / 'kanban' / 'boards'
    4. Path.home() / '.hermes' / 'kanban' / 'boards' (fallback)
    """
    env_override = os.environ.get("KANBAN_BOARDS_ROOT")
    if env_override:
        return Path(env_override)

    # Try real user home (from /etc/passwd — not profile-scoped HOME)
    real_home = None
    try:
        import pwd
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:
        pass
    if real_home:
        candidate = real_home / ".hermes" / "kanban" / "boards"
        if candidate.exists():
            return candidate

    # Fallback
    return Path.home() / ".hermes" / "kanban" / "boards"


def main():
    """Run the migration classifier as a CLI script."""
    import argparse

    parser = argparse.ArgumentParser(
        description="Kanban flow migration — dry-run classification tool"
    )
    parser.add_argument(
        "--board", action="append", dest="boards", default=[],
        help="Board name(s) to classify (repeatable). "
             "Use 'miniapp', 'profile-factory', 'wilson-proposals'.",
    )
    parser.add_argument(
        "--all-boards", action="store_true",
        help="Classify all known boards (miniapp, profile-factory, wilson-proposals).",
    )
    parser.add_argument(
        "--db-path", default=None,
        help="Path to a specific DB file. When set, --board uses an arbitrary name.",
    )
    parser.add_argument(
        "--dry-run", action="store_true", default=True,
        help="Dry-run mode (default: always on — no mutations).",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Output JSON report to stdout.",
    )
    parser.add_argument(
        "--output-dir", default=None,
        help="Directory to write report files (one per board).",
    )
    parser.add_argument(
        "--verify", action="store_true",
        help="Run verification twice and report idempotency.",
    )
    args = parser.parse_args()

    # Determine boards
    boards = args.boards
    if args.all_boards:
        boards = ["miniapp", "profile-factory", "wilson-proposals"]
    if not boards:
        parser.print_help()
        sys.exit(1)

    boards_root = _get_boards_root()
    results = []
    all_pass = True

    for board_name in boards:
        if args.db_path:
            db_path = Path(args.db_path)
        else:
            db_path = boards_root / board_name / "kanban.db"

        if not db_path.exists():
            print(f"ERROR: Board DB not found: {db_path}", file=sys.stderr)
            all_pass = False
            continue

        # Copy the DB to a temp location for safety
        import tempfile
        import shutil

        tmp_dir = Path(tempfile.mkdtemp(prefix=f"migrate-{board_name}-"))
        copy_path = tmp_dir / "kanban.db"

        src_conn = sqlite3.connect(str(db_path))
        dst_conn = sqlite3.connect(str(copy_path))
        src_conn.backup(dst_conn)
        src_conn.close()
        dst_conn.close()

        # Classify on the copy
        cconn = sqlite3.connect(str(copy_path))
        cconn.row_factory = sqlite3.Row
        try:
            result = classify_board_tasks(cconn, board_name)
            report = generate_dry_run_report(
                board_name=board_name,
                db_path=str(copy_path),
                classifications=result.get("classifications", []),
                stats=result.get("stats", {}),
                db_checksum=copy_path.stat().st_size,
            )

            if args.verify:
                verification = verify_idempotent(cconn, board_name)
                report["verification"] = verification
                if verification["passed"]:
                    print(f"[OK] {board_name}: idempotent "
                          f"({verification['run1_count']} classifications, "
                          f"0 diff)")
                else:
                    print(f"[FAIL] {board_name}: NOT idempotent! "
                          f"Diff added={verification['diff_added']}, "
                          f"removed={verification['diff_removed']}")
                    all_pass = False

            results.append(report)
            print(f"[OK] {board_name}: {len(result['classifications'])} "
                  f"classifications ({result['stats']['ambiguous']} ambiguous)")
        finally:
            cconn.close()

        # Cleanup temp dir
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if args.json:
        # Output JSON for all boards
        output = {
            "reports": results,
            "all_pass": all_pass,
            "generated_at": int(time.time()),
        }
        if args.output_dir:
            out_dir = Path(args.output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            for report in results:
                board = report["board"]
                out_path = out_dir / f"{board}-migration-report.json"
                with open(out_path, "w") as f:
                    json.dump(report, f, indent=2, ensure_ascii=False)
                print(f"  Report written: {out_path}")
        else:
            print(json.dumps(output, indent=2, ensure_ascii=False))

    sys.exit(0 if all_pass else 1)


if __name__ == "__main__":
    main()
