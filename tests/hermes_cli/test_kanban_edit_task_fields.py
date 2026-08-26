"""Tests for kb.edit_task_fields — bounded generic edit of safe metadata.

LLM-free by design.
"""

from __future__ import annotations

import pytest
from pathlib import Path

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _task(
    conn,
    *,
    status="todo",
    title="task",
    body="body",
    priority=0,
    assignee="tester",
) -> str:
    tid = kb.create_task(
        conn,
        title=title,
        body=body,
        priority=priority,
        assignee=assignee,
    )
    conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
    return tid


def _create_running_claimed_task(conn) -> str:
    tid = kb.create_task(conn, title="running", assignee="worker")
    kb.claim_task(conn, tid, claimer="worker", ttl_seconds=900)
    return tid


def test_edit_task_fields_edits_and_emits_event_and_comment(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn, title="old title", body="old body", priority=10)
        assert kb.get_task(conn, tid).title == "old title"

    with kb.connect() as conn:
        ok = kb.edit_task_fields(
            conn,
            tid,
            title="new title",
            body="new body",
            priority=5,
            author="editor",
        )
    assert ok is True

    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task.title == "new title"
        assert task.body == "new body"
        assert task.priority == 5
        comments = kb.list_comments(conn, tid)
        assert len(comments) == 1
        assert comments[0].author == "editor"
        assert "Edited — updated title, body, priority" in comments[0].body
        events = kb.list_events(conn, tid)
        assert any(e.kind == "edited_fields" for e in events)
        edited_event = next(e for e in events if e.kind == "edited_fields")
        assert edited_event.payload["changed_fields"] == ["title", "body", "priority"]
        assert edited_event.payload["by"] == "editor"


def test_edit_task_fields_idempotent_when_no_change(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn, title="same", body="same", priority=1)
    # First edit
    with kb.connect() as conn:
        ok1 = kb.edit_task_fields(
            conn,
            tid,
            title="same",
            body="same",
            priority=1,
            author="editor",
        )
    assert ok1 is False  # idempotent: nothing changed
    # Second edit with same values
    with kb.connect() as conn:
        ok2 = kb.edit_task_fields(
            conn,
            tid,
            title="same",
            body="same",
            priority=1,
            author="editor",
        )
    assert ok2 is False


def test_edit_task_fields_partial_change(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn, title="t", body="b", priority=0)
    with kb.connect() as conn:
        ok = kb.edit_task_fields(
            conn,
            tid,
            title="T",
            body=None,
            priority=None,
            author="editor",
        )
    assert ok is True
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
        assert task.title == "T"
        assert task.body == "b"  # unchanged
        assert task.priority == 0  # unchanged
        comments = kb.list_comments(conn, tid)
        assert len(comments) == 1
        assert "Edited — updated title" in comments[0].body


def test_edit_task_fields_rejects_blank_title(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn, title="ok", body="b")
    with kb.connect() as conn, pytest.raises(ValueError, match="title cannot be blank"):
        kb.edit_task_fields(conn, tid, title="   ", body=None, author="editor")


def test_edit_task_fields_rejects_missing_task(kanban_home):
    with kb.connect() as conn:
        ok = kb.edit_task_fields(conn, "no-such-task", title="x", author="editor")
    assert ok is False


def test_edit_task_fields_rejects_triage_task(kanban_home):
    with kb.connect() as conn:
        tid = kb.create_task(
            conn, title="triage", body="b", assignee="spec", triage=True
        )
        assert kb.get_task(conn, tid).status == "triage"
    with kb.connect() as conn:
        ok = kb.edit_task_fields(conn, tid, title="new", author="editor")
    assert ok is False


def test_edit_task_fields_rejects_archived_task(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn, status="archived", title="archived")
    with kb.connect() as conn, pytest.raises(
        RuntimeError, match="cannot edit archived task"
    ):
        kb.edit_task_fields(conn, tid, title="new", author="editor")


def test_edit_task_fields_rejects_running_claimed_task(kanban_home):
    with kb.connect() as conn:
        tid = _create_running_claimed_task(conn)
        # confirm it's running and claimed
        task = kb.get_task(conn, tid)
        assert task.status == "running"
        assert task.claim_lock is not None
    with kb.connect() as conn, pytest.raises(
        RuntimeError, match="cannot edit.*currently running"
    ):
        kb.edit_task_fields(conn, tid, title="new", author="editor")
    # every editable field is equally guarded on a claimed running task
    # (fail-closed: priority-only edits must not slip past the guard)
    with kb.connect() as conn, pytest.raises(
        RuntimeError, match="cannot edit.*currently running"
    ):
        kb.edit_task_fields(conn, tid, body="new body", author="editor")
    with kb.connect() as conn, pytest.raises(
        RuntimeError, match="cannot edit.*currently running"
    ):
        kb.edit_task_fields(conn, tid, priority=99, author="editor")
    # an idempotent replay of unchanged values on the running task is allowed
    with kb.connect() as conn:
        task = kb.get_task(conn, tid)
        ok = kb.edit_task_fields(
            conn,
            tid,
            title=task.title,
            body=task.body,
            priority=int(task.priority or 0),
            author="editor",
        )
    assert ok is False
    # after reclaim, editing should work (status -> ready)
    with kb.connect() as conn:
        kb.reclaim_task(conn, tid, reason="done")
        task = kb.get_task(conn, tid)
        assert task.status == "ready"  # reclaim resets to ready (or todo if parents unfinished)
    with kb.connect() as conn:
        ok = kb.edit_task_fields(
            conn,
            tid,
            title="edited after reclaim",
            author="editor",
        )
    assert ok is True


def test_edit_task_fields_enforces_length_limits(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn)
    long_title = "x" * 513
    long_body = "y" * 64001
    with kb.connect() as conn, pytest.raises(ValueError, match="title exceeds"):
        kb.edit_task_fields(conn, tid, title=long_title, author="editor")
    with kb.connect() as conn, pytest.raises(ValueError, match="body exceeds"):
        kb.edit_task_fields(conn, tid, body=long_body, author="editor")


def test_edit_task_fields_requires_at_least_one_field(kanban_home):
    with kb.connect() as conn:
        tid = _task(conn)
    with kb.connect() as conn, pytest.raises(ValueError, match="requires at least one"):
        kb.edit_task_fields(conn, tid, title=None, body=None, priority=None, author="editor")