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
    kb.init_db()
    return home


def test_legacy_db_migrates_nullable_outcome_and_gate_fields(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT, assignee TEXT,
            status TEXT NOT NULL, priority INTEGER, created_by TEXT,
            created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch', workspace_path TEXT,
            claim_lock TEXT, claim_expires INTEGER
        );
        CREATE TABLE task_links (parent_id TEXT NOT NULL, child_id TEXT NOT NULL,
                                PRIMARY KEY (parent_id, child_id));
        INSERT INTO tasks (
            id, title, status, priority, created_at, workspace_kind
        ) VALUES
            ('legacy', 'unchanged', 'done', 7, 123, 'scratch'),
            ('legacy-child', 'dependent', 'todo', 3, 124, 'scratch');
        INSERT INTO task_links (parent_id, child_id)
        VALUES ('legacy', 'legacy-child');
        """
    )
    conn.commit()
    conn.close()

    with kb.connect(path) as migrated:
        task_columns = {row["name"] for row in migrated.execute("PRAGMA table_info(tasks)")}
        link_columns = {row["name"] for row in migrated.execute("PRAGMA table_info(task_links)")}
        assert {"outcome", "gate_type", "gate_payload", "artifact_generation"} <= task_columns
        assert {"required_status", "required_outcomes", "required_artifact_generation"} <= link_columns
        legacy = migrated.execute("SELECT * FROM tasks WHERE id = 'legacy'").fetchone()
        assert (legacy["title"], legacy["status"], legacy["priority"]) == (
            "unchanged", "done", 7,
        )
        assert legacy["outcome"] is None
        assert legacy["gate_type"] is None
        assert legacy["gate_payload"] is None
        assert legacy["artifact_generation"] is None
        legacy_link = migrated.execute(
            "SELECT * FROM task_links WHERE parent_id = 'legacy' "
            "AND child_id = 'legacy-child'"
        ).fetchone()
        assert legacy_link is not None
        assert legacy_link["required_status"] is None
        assert legacy_link["required_outcomes"] is None
        assert legacy_link["required_artifact_generation"] is None


def test_done_needs_changes_does_not_satisfy_accept_edge(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes")
        assert kb.get_task(conn, child).status == "todo"
        assert not kb.dependency_is_satisfied(conn, parent, child)
        assert kb.recompute_ready(conn) == 0


def test_done_accept_promotes_once(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        assert kb.get_task(conn, child).status == "todo"
        kb.complete_task(conn, parent, outcome="accept")
        assert kb.get_task(conn, child).status == "ready"
        assert kb.recompute_ready(conn) == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = ? AND kind = 'promoted'",
            (child,),
        ).fetchone()[0] == 1


def test_legacy_unconditional_edge_accepts_done_or_archived(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        child = kb.create_task(conn, title="child")
        kb.link_tasks(conn, parent, child)
        kb.complete_task(conn, parent)
        assert kb.dependency_is_satisfied(conn, parent, child)
        assert kb.get_task(conn, child).status == "ready"


def test_typed_gate_fields_round_trip(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="waiting")
        conn.execute(
            "UPDATE tasks SET gate_type = ?, gate_payload = ? WHERE id = ?",
            ("human_decision", '{"owner":"operator"}', task_id),
        )
        task = kb.get_task(conn, task_id)
        assert task.gate_type == "human_decision"
        assert task.gate_payload == {"owner": "operator"}


def test_legacy_unconditional_edge_accepts_archived(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        child = kb.create_task(conn, title="child")
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (parent,))
        kb.link_tasks(conn, parent, child)
        assert kb.dependency_is_satisfied(conn, parent, child)
        assert kb.get_task(conn, child).status == "ready"


def test_conditional_edge_requires_done_not_archived(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="accept")
        conn.execute("UPDATE tasks SET status = 'archived' WHERE id = ?", (parent,))
        assert not kb.dependency_is_satisfied(conn, parent, child)


@pytest.mark.parametrize("gate_type", ["", "unknown", 7, True])
def test_create_task_rejects_invalid_gate_type(kanban_home, gate_type):
    with kb.connect() as conn:
        with pytest.raises(ValueError, match="gate_type"):
            kb.create_task(conn, title="gated", gate_type=gate_type)


def test_create_task_normalizes_gate_type(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="gated", gate_type=" HUMAN_DECISION ")
        assert kb.get_task(conn, task_id).gate_type == "human_decision"


def test_complete_task_normalizes_outcome(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="review")
        assert kb.complete_task(conn, task_id, outcome="  NeEdS_ChAnGeS  ")
        assert kb.get_task(conn, task_id).outcome == "needs_changes"


@pytest.mark.parametrize("outcome", ["", "   ", "unknown", 7, True])
def test_complete_task_rejects_invalid_outcome(kanban_home, outcome):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="review")
        with pytest.raises(ValueError, match="outcome"):
            kb.complete_task(conn, task_id, outcome=outcome)
        assert kb.get_task(conn, task_id).status == "ready"


def test_complete_task_preserves_none_outcome_compatibility(kanban_home):
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="legacy completion")
        assert kb.complete_task(conn, task_id)
        assert kb.get_task(conn, task_id).outcome is None
