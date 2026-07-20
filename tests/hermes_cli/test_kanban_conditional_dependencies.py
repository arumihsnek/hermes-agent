from __future__ import annotations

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


def test_dependency_predicate_checks_status_outcome_and_generation(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="produce")
        child = kb.create_task(conn, title="consume")
        kb.link_tasks(
            conn,
            parent,
            child,
            required_status="done",
            required_outcomes=["accept"],
            required_artifact_generation=2,
        )
        kb.complete_task(conn, parent, outcome="accept")
        assert not kb.dependency_is_satisfied(conn, parent, child)
        conn.execute("UPDATE tasks SET artifact_generation = 2 WHERE id = ?", (parent,))
        assert kb.dependency_is_satisfied(conn, parent, child)


def test_link_tasks_demotes_ready_for_unsatisfied_conditional_parent(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.complete_task(conn, parent, outcome="needs_changes")
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        assert kb.get_task(conn, child).status == "todo"


def test_claim_task_rechecks_conditional_dependency(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        kb.complete_task(conn, parent, outcome="needs_changes")
        assert kb.claim_task(conn, child) is None
        assert kb.get_task(conn, child).status == "todo"


def test_manual_promote_obeys_conditional_dependency(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes")
        ok, error = kb.promote_task(conn, child, actor="operator")
        assert not ok
        assert error and parent in error
        assert kb.get_task(conn, child).status == "todo"


def test_unblock_task_obeys_conditional_dependency(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes")
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (child,))
        assert kb.unblock_task(conn, child)
        assert kb.get_task(conn, child).status == "todo"
