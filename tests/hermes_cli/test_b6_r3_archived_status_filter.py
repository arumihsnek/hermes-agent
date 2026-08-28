"""B6-R3: archived/done historical tasks must not be retroauthorizable.

Covers t_df66ba6d REVIEW-R2.2 — materialize_human_gate previously did a blind
SELECT 1 without a status check so archived rows could bind a new gate. This
suite proves archived/done deterministically fail closed while a legitimate
active governed task (blocked/todo) still materializes. Isolated tmp boards.
"""
from __future__ import annotations

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.recovery_governance import ensure_governance_schema, materialize_human_gate


def _conn(tmp_path):
    path = tmp_path / "board" / "kanban.db"
    conn = kb.connect(path)
    ensure_governance_schema(conn)
    return conn


def _gate(conn, task_id, *, gate_id, from_sha="a" * 40, to_sha="b" * 40):
    return materialize_human_gate(
        conn,
        gate_id=gate_id,
        decision="YES",
        scope="recovery",
        task_id=task_id,
        candidate_from_sha=from_sha,
        candidate_to_sha=to_sha,
        authority_ref="review/b6-r3",
        provenance={"validated": True},
    )


def _insert_archived(conn, task_id):
    conn.execute(
        "INSERT INTO tasks(id, title, status, created_at, workspace_kind, created_by) "
        "VALUES(?, ?, 'archived', 1, 'scratch', 'coder')",
        (task_id, f"historical {task_id}"),
    )


def _insert_done(conn, task_id):
    conn.execute(
        "INSERT INTO tasks(id, title, status, created_at, workspace_kind, created_by) "
        "VALUES(?, ?, 'done', 1, 'scratch', 'coder')",
        (task_id, f"historical {task_id}"),
    )


def test_b6_r3_archived_task_cannot_be_retroauthorized(tmp_path):
    conn = _conn(tmp_path)
    _insert_archived(conn, "t_64d182d4")
    assert conn.execute("SELECT status FROM tasks WHERE id=?", ("t_64d182d4",)).fetchone()[0] == "archived"
    with pytest.raises(ValueError, match="terminal"):
        _gate(conn, "t_64d182d4", gate_id="gate-archived")
    assert conn.execute("SELECT COUNT(*) FROM recovery_authorizations").fetchone()[0] == 0
    assert conn.execute("SELECT authority_gate_id FROM tasks WHERE id=?", ("t_64d182d4",)).fetchone()[0] is None


def test_b6_r3_done_task_cannot_be_retroauthorized(tmp_path):
    conn = _conn(tmp_path)
    _insert_done(conn, "t_historical_done")
    with pytest.raises(ValueError, match="terminal"):
        _gate(conn, "t_historical_done", gate_id="gate-done")
    assert conn.execute("SELECT COUNT(*) FROM recovery_authorizations").fetchone()[0] == 0


def test_b6_r3_active_governed_task_still_materializes(tmp_path):
    conn = _conn(tmp_path)
    task_id = kb.create_task(
        conn, title="restore", assignee="operator", created_by="coder",
        operation="recovery", initial_status="blocked",
        candidate_from_sha="a" * 40, candidate_to_sha="b" * 40,
    )
    gid = _gate(conn, task_id, gate_id="gate-active")
    assert gid == "gate-active"
    row = conn.execute(
        "SELECT gate_id, task_id, consumption_state, scope FROM recovery_authorizations WHERE gate_id=?",
        (gid,),
    ).fetchone()
    assert row["task_id"] == task_id
    assert row["scope"] == "recovery"
    assert conn.execute("SELECT authority_gate_id FROM tasks WHERE id=?", (task_id,)).fetchone()[0] == gid


def test_b6_r3_nonexistent_task_still_fails_distinctly(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(ValueError, match="does not exist"):
        _gate(conn, "t_absent", gate_id="gate-absent")
    assert conn.execute("SELECT COUNT(*) FROM recovery_authorizations").fetchone()[0] == 0


def test_b6_r3_failed_archived_attempt_does_not_block_future_active_task(tmp_path):
    conn = _conn(tmp_path)
    _insert_archived(conn, "t_64d182d4")
    with pytest.raises(ValueError):
        _gate(conn, "t_64d182d4", gate_id="gate-retry")
    active = kb.create_task(
        conn, title="restore-2", assignee="operator", created_by="coder",
        operation="recovery", initial_status="blocked",
        candidate_from_sha="a" * 40, candidate_to_sha="b" * 40,
    )
    gid = _gate(conn, active, gate_id="gate-after-archived-fail")
    assert conn.execute("SELECT COUNT(*) FROM recovery_authorizations").fetchone()[0] == 1
    assert conn.execute("SELECT authority_gate_id FROM tasks WHERE id=?", (active,)).fetchone()[0] == gid
