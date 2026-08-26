"""Regression: Human Gate floor guard (DOGFOOD-P0 G7-G10 0/0 collapse).

Requires the board never collapse to 0 RUNNING/0 READY while unresolved
work remains just because a conductor parked on a Human Gate. Only the
conductor (kanban-coordinator) has succession duty; the gate card itself
is never refused (fail-closed). Checks are canonical (DB counts), not
worker self-report.

Requirements under test (from DESIGN.md):
- gate-wait: conductor blocked with unresolved work but no successor is refused.
- consumed-gate lifecycle: consumed gate done + executor ready is not idle.
- stale conductor snapshots: canonical counts govern, not worker self-report.
- 0/0 floor guard: board at intentional freeze (no unresolved) allows collapse.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _running(conn, assignee: str, title: str = "t") -> str:
    tid = kb.create_task(conn, title=title, assignee=assignee)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    claimed = kb.claim_task(conn, tid, claimer=assignee)
    assert claimed is not None, tid
    return tid


def _unresolved_todo(conn, title: str = "unresolved") -> str:
    """Create a task that is unresolved but NOT runnable (stays in todo)."""
    tid = kb.create_task(conn, title=title, assignee="worker")
    # Force it to todo regardless of what create_task chose (ready/todo)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (tid,))
    return tid


# ---- 1. Conductor needs_input without successor while unresolved => refused ----

def test_conductor_block_without_successor_refused(kanban_home):
    with kb.connect() as conn:
        hold = _unresolved_todo(conn, title="unresolved")
        cond = _running(conn, "kanban-coordinator", title="conductor")
        try:
            ok = kb.block_task(conn, cond, reason="wait gate", kind="needs_input")
        except kb.FloorGuardWouldCollapseError:
            ok = False
        assert ok is False
        row = kb.get_task(conn, cond)
        assert row is not None and row.status == "running"
        evs = [e for e in kb.list_events(conn, cond) if e.kind == "floor_guard_triggered"]
        assert evs, "expected floor_guard_triggered event"
        assert kb.get_task(conn, hold).status == "todo"


def test_conductor_complete_without_successor_refused(kanban_home):
    with kb.connect() as conn:
        _unresolved_todo(conn, title="unresolved")
        cond = _running(conn, "kanban-coordinator", title="conductor")
        with pytest.raises(kb.FloorGuardWouldCollapseError):
            kb.complete_task(conn, cond, summary="done")
        assert kb.get_task(conn, cond).status == "running"


# ---- 2. Gate card itself (non-conductor) blocks without successor => allowed ----

def test_gate_card_blocks_without_successor_allowed(kanban_home):
    with kb.connect() as conn:
        _unresolved_todo(conn, title="unresolved")
        gate = _running(conn, "kanban-worker", title="HUMAN-GATE")
        ok = kb.block_task(conn, gate, reason="gate wait", kind="needs_input")
        assert ok is True
        assert kb.get_task(conn, gate).status == "blocked"


# ---- 3. Conductor with successor READY/RUNNING => allowed ----

def test_conductor_with_successor_allowed(kanban_home):
    with kb.connect() as conn:
        _unresolved_todo(conn, title="unresolved")
        cond = _running(conn, "kanban-coordinator", title="conductor")
        successor = kb.create_task(conn, title="hygiene", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (successor,))
        ok = kb.block_task(conn, cond, reason="wait gate", kind="needs_input")
        assert ok is True
        assert kb.get_task(conn, cond).status == "blocked"


def test_conductor_complete_with_created_cards_successor_allowed(kanban_home):
    with kb.connect() as conn:
        _unresolved_todo(conn, title="unresolved")
        cond = _running(conn, "kanban-coordinator", title="conductor")
        succ = kb.create_task(conn, title="succ", assignee="worker", parents=[])
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (succ,))
            # _verify_created_cards requires same assignee or linked-child proof
            cond_row = conn.execute("SELECT assignee FROM tasks WHERE id=?", (cond,)).fetchone()
            cond_assignee = cond_row["assignee"] if cond_row else "kanban-coordinator"
            conn.execute("UPDATE tasks SET created_by=? WHERE id=?", (cond_assignee, succ))
            conn.execute(
                "INSERT OR IGNORE INTO task_links (parent_id, child_id) VALUES (?, ?)",
                (cond, succ),
            )
        ok = kb.complete_task(conn, cond, summary="done", created_cards=[succ])
        assert ok is True


# ---- 4. 0/0 intentional freeze (no unresolved) => allowed ----

def test_no_unresolved_work_intentional_freeze_allows_collapse(kanban_home):
    with kb.connect() as conn:
        cond = _running(conn, "kanban-coordinator", title="conductor")
        ok = kb.block_task(conn, cond, reason="freeze", kind="needs_input")
        assert ok is True


# ---- 5. Consumed gate lifecycle: done gate + executor ready is not stall ----

def test_consumed_gate_with_executor_ready_not_idle(kanban_home):
    with kb.connect() as conn:
        gate = kb.create_task(conn, title="gate", assignee="kanban-worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (gate,))
        kb.claim_task(conn, gate, claimer="kanban-worker")
        kb.complete_task(conn, gate, summary="consumed YES")
        assert kb.get_task(conn, gate).status == "done"
        executor = kb.create_task(conn, title="executor", assignee="worker")
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (executor,))
        cond = _running(conn, "kanban-coordinator", title="conductor")
        ok = kb.block_task(conn, cond, reason="post-gate", kind="needs_input")
        assert ok is True


# ---- 6. Canonical counts govern (stale self-report ignored) ----

def test_canonical_counts_stale_report_ignored(kanban_home):
    with kb.connect() as conn:
        _unresolved_todo(conn, title="unresolved")
        cond = _running(conn, "kanban-coordinator", title="conductor")
        with pytest.raises(kb.FloorGuardWouldCollapseError):
            kb.complete_task(conn, cond, summary="worker claims no unresolved but DB says yes")


# ---- 7. Created_cards phantom still rejected as stale-proof ----

def test_created_cards_phantom_still_hallucinated_when_floor_guard_would_fire(kanban_home):
    with kb.connect() as conn:
        _unresolved_todo(conn, title="unresolved")
        cond = _running(conn, "kanban-coordinator", title="conductor")
        with pytest.raises((kb.FloorGuardWouldCollapseError, kb.HallucinatedCardsError)):
            kb.complete_task(conn, cond, summary="done", created_cards=["t_phantom999"])


# ---- 8. Dispatcher counts agree with canonical floor helpers ----

def test_dispatcher_counts_agree_with_floor_helpers(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_system_memory_sample", lambda: {})
    with kb.connect() as conn:
        cond = _running(conn, "kanban-coordinator", title="conductor")
        run_count = kb.count_running_tasks(conn)
        runnable_running, runnable_ready = kb._board_runnable_counts(conn)
        assert runnable_running == run_count
        assert runnable_ready == 0
        assert kb._would_collapse_to_idle(conn, cond) is False
        _unresolved_todo(conn, title="todo")
        assert kb._has_unresolved_work(conn, exclude_task_id=cond) is True
        assert kb._would_collapse_to_idle(conn, cond) is True
        ok, _ = kb.check_conductor_floor_guard(conn, cond)
        assert ok is False
