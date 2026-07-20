"""Regression coverage for event-driven dependency waits."""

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


def _running(conn, title: str) -> str:
    task_id = kb.create_task(conn, title=title, assignee="worker")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (task_id,))
    assert kb.claim_task(conn, task_id, claimer="worker") is not None
    return task_id


def test_dependency_wait_is_sticky_until_watched_parent_changes(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "review")
        child = _running(conn, "integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes", result="fix it")

        assert kb.block_task(
            conn,
            child,
            reason="waiting for review ACCEPT",
            kind="dependency",
            wait_on_task_id=parent,
            required_outcomes=["accept"],
        )
        waiting = kb.get_task(conn, child)
        assert waiting.status == "todo"
        assert waiting.gate_type == "dependency"
        assert waiting.gate_payload["wait_on_task_id"] == parent
        assert waiting.gate_payload["wait_on_event_id"]

        for _ in range(100):
            assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, child).status == "todo"

        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        kb.complete_task(conn, parent, outcome="accept", result="accepted")
        assert kb.get_task(conn, child).status == "ready"
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, child).status == "ready"


def test_dependency_wait_wakes_once_after_matching_parent_revision(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "review")
        child = _running(conn, "integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes", result="fix it")
        kb.block_task(
            conn,
            child,
            reason="waiting for review ACCEPT",
            kind="dependency",
            wait_on_task_id=parent,
            required_outcomes=["accept"],
        )

        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (parent,))
        assert kb.claim_task(conn, parent, claimer="worker") is not None
        kb.complete_task(conn, parent, outcome="accept", result="accepted")
        assert kb.get_task(conn, child).status == "ready"
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, child).status == "ready"


def test_human_and_external_gates_are_not_polled(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        task = _running(conn, "waiting")
        for kind in ("needs_input", "transient"):
            assert kb.block_task(conn, task, reason="unchanged", kind=kind)
            assert kb.recompute_ready(conn) == 0
            assert kb.get_task(conn, task).status == "blocked"
            assert kb.unblock_task(conn, task)
            assert kb.claim_task(conn, task, claimer="worker") is not None


def test_dependency_wait_tool_schema_exposes_predicate_fields() -> None:
    from tools.kanban_tools import KANBAN_BLOCK_SCHEMA

    properties = KANBAN_BLOCK_SCHEMA["parameters"]["properties"]
    assert {"wait_on_task_id", "required_outcomes", "wait_on_event_id"} <= set(properties)
