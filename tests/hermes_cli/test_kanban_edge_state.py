"""Regression: DISPATCH-EDGE-STATE-AWARENESS P0 (t_31d1c67f / t_36a87b51).

Incident: retired/rebound task_links edges must carry NO gating power;
an archived parent is NOT satisfying on the dispatch fallback; legacy
2-column task_links must remain promotable without migration.

Covers: retire-with-replacement drops retired parents from dispatch
reasons; promotion iff all ACTIVE parents done; legacy DB unaffected;
claim_task undone-guard honors active edges only; task_graph excludes
retired edges; _parents_satisfied allows completion when only retired
parents remain unsatisfied.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kb.connect() as c:
        yield c


def _harnessed_task(conn, *, status="todo", assignee="tester"):
    """Create a task and force status/assignee without ceremony."""
    tid = kb.create_task(conn, title=f"t-{status}", assignee=assignee)
    # create_task lands filtered statuses through the normal path; here we
    # force the stored row to exactly the requested terminal/nonterminal
    # value so edge-state semantics are tested, not create_task validation.
    conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
    return tid


def test_retire_with_replacement_drops_retired_parent_from_active_sets(conn):
    # Build: retired parent R (todo, ghost), replacement S (done, active), child C (todo).
    # Incident pattern: run-1138 retired E1..E9 and installed replacements.
    retired_parent = _harnessed_task(conn, status="todo")
    replacement_parent = _harnessed_task(conn, status="done")
    child = _harnessed_task(conn, status="todo")

    kb.link_tasks(conn, retired_parent, child)
    kb.link_tasks(conn, replacement_parent, child)

    # Soft-retire the ghost edge.
    conn.execute(
        "UPDATE task_links SET edge_state='retired', retired_at=?, retired_by=? "
        "WHERE parent_id=? AND child_id=?",
        (1700000000, "rebind-test", retired_parent, child),
    )

    # Invariants mirrored from acceptance: only active parents gate.
    assert kb.parent_ids(conn, child) == [replacement_parent]
    assert kb.child_ids(conn, retired_parent) == []
    assert kb.child_ids(conn, replacement_parent) == [child]

    ctx = kb.task_graph_context(conn, child)
    assert [p["id"] for p in ctx["parents"]] == [replacement_parent]

    # Promotion: all ACTIVE parents are done => should succeed despite the
    # retired ghost still being todo/archived/superseded in the tasks table.
    ok, err = kb.promote_task(conn, child, actor="tester")
    assert ok, err
    assert kb.get_task(conn, child).status == "ready"

    # Flip replacement to undone => promotion must now refuse.
    conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (child,))
    conn.execute("UPDATE tasks SET status='todo' WHERE id=?", (replacement_parent,))
    ok2, err2 = kb.promote_task(conn, child, actor="tester")
    assert not ok2
    assert replacement_parent in (err2 or "")


def test_claim_task_honors_active_edges_only(conn):
    # Child ready while its only ACTIVE parent is undone must be rejected
    # and demoted to todo; a retired undone parent alone must NOT block claim.
    active_parent = _harnessed_task(conn, status="todo")
    retired_parent = _harnessed_task(conn, status="todo")
    child = _harnessed_task(conn, status="todo")

    kb.link_tasks(conn, active_parent, child)
    kb.link_tasks(conn, retired_parent, child)

    # Initially both edges active => undone set includes both parents
    assert not kb._parents_satisfied(conn, child)

    # Retire the second parent's edge => only active_parent remains gating
    conn.execute(
        "UPDATE task_links SET edge_state='retired' WHERE parent_id=? AND child_id=?",
        (retired_parent, child),
    )
    assert not kb._parents_satisfied(conn, child)

    # Make active parent done => gate clears despite retired parent still todo
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (active_parent,))
    assert kb._parents_satisfied(conn, child)

    conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (child,))
    claimed = kb.claim_task(conn, child)
    assert claimed is not None
    assert claimed.status == "running"


def test_legacy_two_column_task_links_unaffected(tmp_path, monkeypatch):
    # Legacy DB that predates the edge_state columns (task_links = 2 cols)
    # must remain promotable — module must not assume columns exist.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    home = tmp_path / ".hermes"
    home.mkdir(exist_ok=True)
    db_path = tmp_path / ".hermes" / "legacy-links.db"

    raw = sqlite3.connect(str(db_path))
    raw.row_factory = sqlite3.Row
    # Minimal tasks table sufficient for link/claim/promotion gates
    raw.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, "
        "status TEXT NOT NULL, assignee TEXT, priority INTEGER DEFAULT 0, "
        "created_at INTEGER, body TEXT, workspace_kind TEXT, workspace_path TEXT)"
    )
    raw.execute(
        "CREATE TABLE task_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL, "
        "PRIMARY KEY (parent_id, child_id))"
    )
    raw.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('p','parent','done',1)")
    raw.execute("INSERT INTO tasks (id, title, status, assignee, created_at) VALUES ('c','child','todo','x',1)")
    raw.execute("INSERT INTO task_links (parent_id, child_id) VALUES ('p','c')")
    raw.commit()

    # Module must detect missing edge_state and treat rows as all-active.
    assert kb._task_links_has_edge_state(raw) is False
    assert kb.parent_ids(raw, "c") == ["p"]
    assert kb.child_ids(raw, "p") == ["c"]
    assert kb._parents_satisfied(raw, "c") is True

    # Idempotent migration must add columns + indexes without touching data.
    kb._migrate_task_links_edge_contract(raw)
    assert kb._task_links_has_edge_state(raw) is True
    assert kb.parent_ids(raw, "c") == ["p"]

    # Second call must be idempotent.
    kb._migrate_task_links_edge_contract(raw)
    assert kb._task_links_has_edge_state(raw) is True

    raw.execute("PRAGMA integrity_check")
    assert raw.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    raw.close()


def test_task_graph_excludes_retired_edges(conn):
    a = _harnessed_task(conn, status="done")
    b = _harnessed_task(conn, status="todo")
    child = _harnessed_task(conn, status="todo")

    kb.link_tasks(conn, a, child)
    kb.link_tasks(conn, b, child)

    conn.execute(
        "UPDATE task_links SET edge_state='retired' WHERE parent_id=? AND child_id=?",
        (b, child),
    )

    ctxs = kb.task_graph_contexts(conn, [child])
    assert [p["id"] for p in ctxs[child]["parents"]] == [a]

    # _parents_satisfied must not be held hostage by the retired parent.
    assert kb._parents_satisfied(conn, child) is True


def test_recompute_ready_promotes_only_when_all_active_parents_done(conn):
    p_active = _harnessed_task(conn, status="todo")
    p_retired = _harnessed_task(conn, status="todo")
    child = _harnessed_task(conn, status="todo")

    kb.link_tasks(conn, p_active, child)
    kb.link_tasks(conn, p_retired, child)
    conn.execute(
        "UPDATE task_links SET edge_state='retired' WHERE parent_id=? AND child_id=?",
        (p_retired, child),
    )

    # One active parent still todo => stays todo
    n = kb.recompute_ready(conn)
    assert kb.get_task(conn, child).status == "todo"

    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (p_active,))
    n2 = kb.recompute_ready(conn)
    assert n2 >= 1
    assert kb.get_task(conn, child).status == "ready"
