"""Tests for task-scoped worker authorization (Task 6 — RED 1-3).

A worker (``HERMES_KANBAN_TASK`` set) may only mutate its own lifecycle;
coordinators/reconcilers have scoped mutation access.

RED assertions
--------------
1. A worker with ``HERMES_KANBAN_TASK=t_source`` **cannot** archive,
   unlink, assign, reclaim, or unblock *another* task.
2. It **can** heartbeat, comment, complete, block its own active run.
3. Coordinator/reconciler capability permits scoped mutations and
   records ``actor_profile`` / ``actor_task_id`` in event payloads.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_actor as ka
from hermes_cli import kanban_db as kb


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_actor_cache():
    """Clear actor cache before each test so env changes take effect."""
    ka.reset_actor_cache()
    yield
    ka.reset_actor_cache()


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated kanban environment with test-mode sentinel."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "kanban").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_TEST", "1")
    monkeypatch.setenv("HERMES_PROFILE", "test-runner")
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    """Open a connection to the test board."""
    c = kb.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def coordinator_env(monkeypatch):
    """Clear task-scope env so the actor resolves as coordinator."""
    ka.reset_actor_cache()
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.setenv("HERMES_PROFILE", "coordinator")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_task(conn, title="test", assignee="someone",
                 initial_status=None):
    """Create a task and return its id."""
    kwargs = dict(title=title, assignee=assignee)
    if initial_status is not None:
        kwargs["initial_status"] = initial_status
    return kb.create_task(conn, **kwargs)


def _set_blocked_via_sql(conn, task_id):
    """Set a task's status to 'blocked' directly (bypasses block_task)."""
    conn.execute(
        "UPDATE tasks SET status = 'blocked' WHERE id = ?", (task_id,),
    )
    conn.commit()


def _claim_task(conn, task_id):
    """Claim a task so it's in 'running' state."""
    task = kb.claim_task(conn, task_id, claimer="test-claim")
    assert task is not None, f"could not claim {task_id}"
    return task


# ===========================================================================
# RED 1 — Worker cannot perform coordinator-level operations on other tasks
# ===========================================================================


class TestWorkerCannotMutateOtherTasks:
    """A worker with HERMES_KANBAN_TASK cannot archive/unlink/assign/
    reclaim/unblock a task it does not own."""

    def test_worker_cannot_archive_another_task(self, conn):
        """Worker cannot archive a task it does not own."""
        target = _create_task(conn, title="target")
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.archive_task(conn, target)

    def test_worker_cannot_assign_another_task(self, conn):
        """Worker cannot reassign a task it does not own."""
        target = _create_task(conn, title="target")
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.assign_task(conn, target, "new-owner")

    def test_worker_cannot_reclaim_another_task(self, conn):
        """Worker cannot reclaim a task it does not own."""
        target = _create_task(conn, title="target")
        _claim_task(conn, target)
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.reclaim_task(conn, target)

    def test_worker_cannot_unblock_another_task(self, conn):
        """Worker cannot unblock a task it does not own."""
        target = _create_task(conn, title="blocked-target")
        _set_blocked_via_sql(conn, target)
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.unblock_task(conn, target)

    def test_worker_cannot_unlink_another_task(self, conn):
        """Worker cannot unlink a parent-child edge for another task."""
        parent = _create_task(conn, title="parent")
        child = _create_task(conn, title="child")
        kb.link_tasks(conn, parent, child)
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.unlink_tasks(conn, parent, child)

    def test_worker_cannot_complete_another_task(self, conn):
        """Worker cannot complete a task it does not own."""
        target = _create_task(conn, title="target")
        _claim_task(conn, target)
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.complete_task(conn, target, result="done")

    def test_worker_cannot_block_another_task(self, conn):
        """Worker cannot block a task it does not own."""
        target = _create_task(conn, title="target")
        _claim_task(conn, target)
        ka.reset_actor_cache()
        os.environ["HERMES_KANBAN_TASK"] = "t_other-worker"

        with pytest.raises(ka.ActorAuthorizationError):
            kb.block_task(conn, target, reason="because")


# ===========================================================================
# RED 2 — Worker can heartbeat/comment/complete/block its own task
# ===========================================================================


class TestWorkerCanMutateOwnTask:
    """A worker may perform lifecycle operations on its own task."""

    @pytest.fixture
    def worker_owns_task(self, conn, monkeypatch):
        """Create a task and set HERMES_KANBAN_TASK to match."""
        task_id = _create_task(conn, title="worker-task", assignee="coder")
        _claim_task(conn, task_id)
        ka.reset_actor_cache()
        monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
        monkeypatch.setenv("HERMES_PROFILE", "coder")
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "42")
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", "lock-abc")
        return task_id

    def test_worker_can_complete_own_task(self, conn, worker_owns_task):
        """Worker can complete its own task."""
        result = kb.complete_task(conn, worker_owns_task, result="success")
        assert result is True

        row = conn.execute(
            "SELECT status, result FROM tasks WHERE id = ?",
            (worker_owns_task,),
        ).fetchone()
        assert row["status"] == "done"
        assert row["result"] == "success"

    def test_worker_can_block_own_task(self, conn, worker_owns_task):
        """Worker can block its own task."""
        result = kb.block_task(conn, worker_owns_task, reason="need input")
        assert result is True

        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?",
            (worker_owns_task,),
        ).fetchone()
        assert row["status"] == "blocked"

    def test_worker_can_comment_own_task(self, conn, worker_owns_task):
        """Worker can add a comment to its own task."""
        comment_id = kb.add_comment(
            conn, worker_owns_task, author="coder",
            body="progress update",
        )
        assert comment_id is not None

        comments = kb.list_comments(conn, worker_owns_task)
        assert any(c.body == "progress update" for c in comments)

    def test_worker_can_heartbeat_own_task(self, conn, worker_owns_task):
        """Worker can heartbeat its own active run."""
        result = kb.heartbeat_worker(
            conn, worker_owns_task, note="still working",
        )
        assert result is True

        now = conn.execute(
            "SELECT last_heartbeat_at FROM tasks WHERE id = ?",
            (worker_owns_task,),
        ).fetchone()
        assert now is not None
        assert now["last_heartbeat_at"] is not None


# ===========================================================================
# RED 3 — Coordinator/reconciler can mutate any task and records provenance
# ===========================================================================


class TestCoordinatorCanMutateAnyTask:
    """Coordinator/reconciler scoped mutations are allowed and record
    actor provenance in event payloads."""

    def test_coordinator_can_archive_any_task(self, conn, coordinator_env):
        """Coordinator can archive any task."""
        target = _create_task(conn, title="target")
        result = kb.archive_task(conn, target)
        assert result is True

        row = conn.execute(
            "SELECT status FROM tasks WHERE id = ?", (target,),
        ).fetchone()
        assert row["status"] == "archived"

    def test_coordinator_can_assign_any_task(self, conn, coordinator_env):
        """Coordinator can reassign any task."""
        target = _create_task(conn, title="target", assignee="alice")
        result = kb.assign_task(conn, target, "bob")
        assert result is True

    def test_coordinator_can_reclaim_any_task(self, conn, coordinator_env):
        """Coordinator can reclaim any task."""
        target = _create_task(conn, title="target")
        _claim_task(conn, target)
        result = kb.reclaim_task(conn, target)
        assert result is True

    def test_coordinator_can_complete_any_task(self, conn, coordinator_env):
        """Coordinator can complete any task."""
        target = _create_task(conn, title="target")
        _claim_task(conn, target)
        result = kb.complete_task(conn, target, result="done")
        assert result is True

    def test_coordinator_can_block_any_task(self, conn, coordinator_env):
        """Coordinator can block any task."""
        target = _create_task(conn, title="target")
        _claim_task(conn, target)
        result = kb.block_task(conn, target, reason="blocked")
        assert result is True

    def test_coordinator_can_unblock_any_task(self, conn, coordinator_env):
        """Coordinator can unblock any task."""
        target = _create_task(conn, title="target")
        _set_blocked_via_sql(conn, target)
        result = kb.unblock_task(conn, target)
        assert result is True

    def test_events_contain_actor_provenance(self, conn, coordinator_env):
        """Coordinator mutations record actor_profile and actor_task_id."""
        target = _create_task(conn, title="target")
        kb.archive_task(conn, target)

        events = kb.list_events(conn, target)
        # Find the archive event
        archive_events = [e for e in events if e.kind == "archived"]
        assert len(archive_events) >= 1

        # Event payload should contain actor provenance
        for ev in archive_events:
            if ev.payload and "actor_profile" in ev.payload:
                assert ev.payload["actor_profile"] == "coordinator"
                return

        # If we get here, no event had the provenance stamp
        # (the test will fail when the feature is not yet implemented)
        pytest.fail("no event payload contains actor_profile provenance")
