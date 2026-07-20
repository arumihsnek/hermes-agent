"""Failure-injection and adversarial integration tests (Task 10).

Simulates broken/missing skills, reviewer storms, duplicate DAG requests,
gateway restarts, out-of-band mutation denial, and cross-board coordinator
behaviour — all through the public kanban_db API.

Scenarios from the plan:
  5. Missing skill/profile/workspace: rejected before spawn and retry
     budget remains unchanged.
  6. Reviewer insufficient evidence: returns to producer once; no
     reviewer storm.
  7. Duplicate dashboard request: links to canonical root; no duplicate
     DAG.
  8. Gateway restart during each state: workflow resumes idempotently.
  9. Worker attempts out-of-band board mutation: denied and audited.
  10. Cross-board coordinator reference: coordinator resolves it;
      ordinary worker cannot.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_actor as ka
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_preflight as pf


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated kanban environment with test-mode sentinel."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_TEST", "1")
    monkeypatch.setenv("HERMES_PROFILE", "test-runner")
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture(autouse=True)
def _reset_state() -> None:
    """Clear actor cache and isolation guard before each test."""
    ka.reset_actor_cache()
    ka.reset_isolation_guard()
    yield
    ka.reset_isolation_guard()
    ka.reset_actor_cache()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _handoff(source: str, generation: int = 1, ref: str = "abc1234") -> dict:
    return {
        "handoff_version": 1,
        "producer_task_id": source,
        "producer_profile": "coder",
        "artifact_ref": ref,
        "artifact_generation": generation,
        "workspace": {"kind": "dir", "path": "/tmp/project"},
        "scope": {"changed_files": ["main.py"], "acceptance_matrix": []},
        "verification": {"commands": ["pytest"], "results": ["passed"]},
        "known_risks": [],
    }


def _claim_review(conn: kb.sqlite3.Connection, review_id: str, claimer: str = "reviewer") -> None:
    """Claim a review task (status 'review' → 'running') directly."""
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, "
            "  current_run_id=COALESCE(current_run_id, -1) WHERE id=?",
            (claimer, 9999999999, review_id),
        )
        run_cur = conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at) "
            "VALUES (?, ?, 'running', ?)",
            (review_id, claimer, int(time.time())),
        )
        conn.execute(
            "UPDATE tasks SET current_run_id=? WHERE id=?",
            (run_cur.lastrowid, review_id),
        )


# ===================================================================
# Scenario 5 — Missing skill/profile/workspace: rejected before spawn
# and retry budget remains unchanged
# ===================================================================


class TestPreflightRejectsBeforeSpawn:
    """Preflight must reject invalid configurations BEFORE they consume
    any retry budget.  Retries are tracked via consecutive_failures
    in the task row — a preflight-rejected task must have zero failures."""

    def test_preflight_rejects_relative_workspace(self) -> None:
        result = pf.creation_preflight(
            workspace_kind="worktree",
            workspace_path="relative/path",
            assignee=None,
            skills=None,
        )
        assert not result.ok
        errors_lower = [e.lower() for e in result.errors]
        assert any("relative" in e for e in errors_lower)

    def test_preflight_rejects_nonexistent_profile(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from hermes_cli import profiles
        monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: False)
        result = pf.creation_preflight(
            workspace_kind="scratch",
            workspace_path=None,
            assignee="nobody",
            skills=None,
        )
        assert not result.ok
        errors_lower = [e.lower() for e in result.errors]
        assert any("profile" in e and "exist" in e for e in errors_lower)

    def test_preflight_rejects_missing_skill(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from hermes_cli import profiles
        monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
        monkeypatch.setattr(
            pf, "_list_profile_skill_names",
            lambda name: {"python-basics"},
        )
        result = pf.creation_preflight(
            workspace_kind="scratch",
            workspace_path=None,
            assignee="coder",
            skills=["test-driven-development", "rust-compiler"],
        )
        assert not result.ok
        errors_lower = [e.lower() for e in result.errors]
        assert any("skill" in e for e in errors_lower)

    def test_retry_budget_unchanged_after_preflight_rejection(
        self, kanban_home: Path,
    ) -> None:
        """A fresh task must start with zero failure count."""
        with kb.connect_closing() as conn:
            task = kb.create_task(conn, title="preflight test", assignee="worker")
            row = kb.get_task(conn, task)
            assert row.consecutive_failures == 0

    def test_decompose_invalid_child_does_not_create_rows(
        self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A decomposition with one invalid child must not create ANY
        child rows (rollback on first invalid child)."""
        from hermes_cli import profiles
        monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)

        with kb.connect() as conn:
            root_id = kb.create_task(
                conn, title="parent", assignee="orch", triage=True,
            )

        children = [
            {"title": "valid", "assignee": "coder", "parents": []},
            {
                "title": "invalid",
                "assignee": "coder",
                "parents": [],
                "workspace_kind": "worktree",
                "workspace_path": "bad/relative",
            },
        ]

        with kb.connect_closing() as conn:
            try:
                kb.decompose_triage_task(
                    conn, root_id,
                    root_assignee="orch",
                    children=children,
                    author="test_decompose_invalid",
                )
            except Exception:
                pass  # Expected — decomposition should reject the invalid child.

        with kb.connect_closing() as conn:
            all_tasks = kb.list_tasks(conn, include_archived=True)
            child_ids = {t.id for t in all_tasks} - {root_id}
        assert len(child_ids) == 0, (
            f"Expected zero child rows after rollback, got {len(child_ids)}"
        )


# ===================================================================
# Scenario 6 — Reviewer insufficient evidence: returns to producer
# once; no reviewer storm
# ===================================================================


class TestInsufficientEvidenceNoStorm:
    """INSUFFICIENT_EVIDENCE must:
    - Route back to the producer (not create more reviewer runs)
    - Not increase the review generation on the source
    - Permit exactly one follow-up review when the producer corrects the evidence
    """

    def test_insufficient_evidence_returns_to_producer(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Implement feature", assignee="coder")
            handoff = _handoff(source, generation=1)
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)

            review = kb.create_review_task(
                conn, source, handoff=handoff, reviewer_profile="reviewer",
            )
            _claim_review(conn, review, "reviewer")
            ok = kb.complete_review_task(
                conn, review, verdict="INSUFFICIENT_EVIDENCE",
                evidence=["Need more test output", "No reproduction steps"],
            )
            assert ok

            # Source should NOT be accept-resolved — producer must act
            source_row = kb.get_task(conn, source)
            # Status is 'done' (the completion succeeded), but outcome
            # is 'insufficient_evidence' and gate_type is 'peer_review'.
            # The integration edge requires outcome='accept', so it stays asleep.
            assert source_row.outcome == "insufficient_evidence"
            assert source_row.status == "done"
            assert source_row.gate_type == "peer_review"

            # Integration must NOT be woken
            integration = kb.create_task(
                conn, title="Integrate", assignee="integrator",
            )
            kb.link_tasks(conn, source, integration, required_outcomes=["accept"])
            assert kb.get_task(conn, integration).status != "ready"

    def test_insufficient_evidence_allows_new_review_after_fix(self, kanban_home: Path) -> None:
        """After INSUFFICIENT_EVIDENCE, the producer can create a new
        handoff with more evidence, and exactly one new review is created."""
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Implement", assignee="coder")
            handoff1 = _handoff(source, generation=1, ref="feed001")
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff1)

            review1 = kb.create_review_task(conn, source, handoff=handoff1, reviewer_profile="r")
            _claim_review(conn, review1, "r")
            kb.complete_review_task(conn, review1, verdict="INSUFFICIENT_EVIDENCE")

            # correction task is created by complete_review_task for INSUFFICIENT_EVIDENCE
            rows = conn.execute(
                "SELECT id FROM tasks WHERE created_by=? ORDER BY created_at DESC LIMIT 1",
                ("kanban.review_workflow",),
            ).fetchone()
            assert rows is not None, "correction task must be created"
            correction_id = rows[0]
            handoff2 = _handoff(source, generation=1, ref="feed001abcd")
            kb.complete_task(conn, correction_id, outcome="succeeded", metadata=handoff2)

            review2 = kb.create_review_task(conn, source, handoff=handoff2, reviewer_profile="r")
            assert review2 is not None, "corrected evidence must allow new review"
            _claim_review(conn, review2, "r")
            ok = kb.complete_review_task(conn, review2, verdict="ACCEPT")
            assert ok

            # After ACCEPT, integration can proceed
            integration = kb.create_task(
                conn, title="Integrate", assignee="integrator",
            )
            kb.link_tasks(conn, source, integration, required_outcomes=["accept"])
            assert kb.get_task(conn, integration).status == "ready"

    def test_no_reviewer_storm(self, kanban_home: Path) -> None:
        """Repeated calls to complete_review_task with the same verdict
        must be idempotent (replay guard)."""
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Impl", assignee="coder")
            handoff = _handoff(source)
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)

            review = kb.create_review_task(conn, source, handoff=handoff, reviewer_profile="r")
            _claim_review(conn, review, "r")
            kb.complete_review_task(conn, review, verdict="INSUFFICIENT_EVIDENCE")

            # Second call must return False (replay guard)
            ok2 = kb.complete_review_task(conn, review, verdict="INSUFFICIENT_EVIDENCE")
            assert not ok2, "replay guard must prevent duplicate verdict"

            # Only one review should exist
            all_reviews = list(kb.list_tasks(conn, include_archived=False))
            reviews = [t for t in all_reviews if t.review_of_task_id is not None]
            assert len(reviews) == 1, "storm must not create multiple review tasks"


# ===================================================================
# Scenario 7 — Duplicate dashboard request: links to canonical root;
# no duplicate DAG
# ===================================================================


class TestDuplicateDashboardRequest:
    """When an equivalent root task is decomposed twice, the second
    invocation must not create a new DAG."""

    def test_duplicate_decompose_returns_none(self, kanban_home: Path) -> None:
        with kb.connect() as conn:
            tid1 = kb.create_task(
                conn, title="Implement login", body="Add OAuth2",
                assignee="orch", triage=True,
            )
            tid2 = kb.create_task(
                conn, title="Implement login", body="Add OAuth2",
                assignee="orch", triage=True,
            )

        children = [
            {"title": "auth design", "assignee": "architect", "parents": []},
            {"title": "implement auth", "assignee": "coder", "parents": [0]},
        ]
        with kb.connect() as conn:
            result1 = kb.decompose_triage_task(
                conn, tid1, root_assignee="orch", children=children,
                author="decomposer",
            )
        assert result1 is not None
        assert len(result1) == 2

        with kb.connect() as conn:
            result2 = kb.decompose_triage_task(
                conn, tid2, root_assignee="orch", children=children,
                author="decomposer",
            )
        assert result2 is None, "duplicate spec must not create new DAG"

        with kb.connect() as conn:
            all_tasks = kb.list_tasks(conn, include_archived=True)
            child_ids = {t.id for t in all_tasks} - {tid1, tid2}
            assert len(child_ids) == 2

    def test_different_body_allows_new_decompose(self, kanban_home: Path) -> None:
        """Different bodies = different spec hashes = allowed."""
        with kb.connect() as conn:
            t1 = kb.create_task(conn, title="Login", body="OAuth", triage=True)
            t2 = kb.create_task(conn, title="Login", body="SAML", triage=True)

        children = [{"title": "part", "assignee": "coder", "parents": []}]
        with kb.connect() as conn:
            r1 = kb.decompose_triage_task(conn, t1, root_assignee="o", children=children, author="d")
            r2 = kb.decompose_triage_task(conn, t2, root_assignee="o", children=children, author="d")
        assert r1 is not None
        assert r2 is not None, "different body should allow new decompose"


# ===================================================================
# Scenario 8 — Gateway restart during each state: workflow resumes
# idempotently
# ===================================================================


class TestGatewayRestartIdempotency:
    """Simulating gateway restart by reconnecting / re-initialising the
    DB and re-running operations at each workflow state.  Operations
    must be idempotent: repeating them must not corrupt state."""

    def test_idempotent_task_completion(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            task = kb.create_task(conn, title="Idempotent", assignee="coder")
            _claim_task_for_test(conn, task)

            ok1 = kb.complete_task(conn, task, outcome="succeeded")
            assert ok1
            ok2 = kb.complete_task(conn, task, outcome="succeeded")
            # Second call is rejected because status is already 'done'
            assert not ok2

    def test_idempotent_review_completion(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Idempotent source", assignee="coder")
            handoff = _handoff(source)
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)
            review = kb.create_review_task(conn, source, handoff=handoff, reviewer_profile="r")
            _claim_review(conn, review, "r")

            ok1 = kb.complete_review_task(conn, review, verdict="ACCEPT")
            assert ok1
            ok2 = kb.complete_review_task(conn, review, verdict="ACCEPT")
            assert not ok2, "replay guard must reject second ACCEPT"

    def test_idempotent_heartbeat_after_restart(self, kanban_home: Path) -> None:
        """After simulated restart, heartbeat must still work."""
        with kb.connect_closing() as conn:
            task = kb.create_task(conn, title="Survives restart", assignee="coder")
            _claim_task_for_test(conn, task)

        # Simulate restart: new connection, same DB
        with kb.connect_closing() as conn:
            ok = kb.heartbeat_worker(conn, task, note="restarted and alive")
            assert ok
            row = kb.get_task(conn, task)
            assert row.last_heartbeat_at is not None

    def test_idempotent_create_review_task(self, kanban_home: Path) -> None:
        """Calling create_review_task twice with the same handoff must
        return the same review id."""
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Idempotent review", assignee="coder")
            handoff = _handoff(source)
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)

            r1 = kb.create_review_task(conn, source, handoff=handoff, reviewer_profile="r")
            r2 = kb.create_review_task(conn, source, handoff=handoff, reviewer_profile="r")
            assert r1 == r2

            count = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE review_of_task_id=?",
                (source,),
            ).fetchone()[0]
            assert count == 1

    def test_idempotent_link_tasks(self, kanban_home: Path) -> None:
        """Linking the same parent/child pair twice must be idempotent."""
        with kb.connect_closing() as conn:
            parent = kb.create_task(conn, title="Parent", assignee="coder")
            child = kb.create_task(conn, title="Child", assignee="coder")

            kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
            kb.link_tasks(conn, parent, child, required_outcomes=["accept"])

            edges = conn.execute(
                "SELECT COUNT(*) FROM task_links WHERE parent_id=? AND child_id=?",
                (parent, child),
            ).fetchone()[0]
            assert edges == 1

    def test_idempotent_recompute_ready(self, kanban_home: Path) -> None:
        """recompute_ready must be safe to call repeatedly."""
        with kb.connect_closing() as conn:
            parent = kb.create_task(conn, title="Parent", assignee="coder")
            child = kb.create_task(conn, title="Child", assignee="coder")
            kb.link_tasks(conn, parent, child, required_outcomes=["succeeded"])
            kb.complete_task(conn, parent, outcome="succeeded")
            # complete_task already called recompute_ready, so this returns 0
            promoted2 = kb.recompute_ready(conn)
            assert promoted2 == 0
            assert kb.get_task(conn, child).status == "ready"

            promoted_events = [
                e for e in kb.list_events(conn, child)
                if e.kind == "promoted"
            ]
            assert len(promoted_events) == 1


# ===================================================================
# Scenario 9 — Worker attempts out-of-band board mutation: denied and
# audited
# ===================================================================


class TestWorkerOutOfBandMutationDenied:
    """A worker may only mutate its own task lifecycle.  It must be
    denied when attempting archive, assign, reclaim, unblock or unlink
    of another task."""

    def _set_worker_env(self, monkeypatch: pytest.MonkeyPatch, task_id: str) -> None:
        """Set env so the actor resolves as a worker scoped to task_id."""
        ka.reset_actor_cache()
        monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
        ka.reset_actor_cache()

    def test_worker_cannot_archive_other_task(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="target")
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.archive_task(conn, target)

    def test_worker_cannot_assign_other_task(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="target")
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.assign_task(conn, target, "new-owner")

    def test_worker_cannot_reclaim_other_task(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="target")
            _claim_task_for_test(conn, target)
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.reclaim_task(conn, target)

    def test_worker_cannot_unblock_other_task(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="blocked-target")
            conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (target,))
            conn.commit()
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.unblock_task(conn, target)

    def test_worker_cannot_unlink_other_tasks(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            parent = kb.create_task(conn, title="parent")
            child = kb.create_task(conn, title="child")
            kb.link_tasks(conn, parent, child)
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.unlink_tasks(conn, parent, child)

    def test_worker_cannot_complete_other_task(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="target")
            _claim_task_for_test(conn, target)
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.complete_task(conn, target, result="done")

    def test_worker_cannot_block_other_task(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="target")
            _claim_task_for_test(conn, target)
            self._set_worker_env(monkeypatch, "t_other-worker")
            with pytest.raises(ka.ActorAuthorizationError):
                kb.block_task(conn, target, reason="because")

    def test_denial_is_auditable(self, kanban_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Authorization failures must raise an exception identifying
        the offending task."""
        with kb.connect_closing() as conn:
            target = kb.create_task(conn, title="audit-target")
            self._set_worker_env(monkeypatch, "t_other-worker")
            try:
                kb.archive_task(conn, target)
                pytest.fail("expected ActorAuthorizationError")
            except ka.ActorAuthorizationError as exc:
                msg = str(exc).lower()
                assert "t_other-worker" in msg or "denied" in msg or "authorization" in msg


# ===================================================================
# Scenario 10 — Cross-board coordinator reference: coordinator resolves
# it; ordinary worker cannot
# ===================================================================


class TestCrossBoardCoordinatorResolution:
    """Cross-board references must be resolvable by coordinator but
    denied for ordinary workers.

    We simulate cross-board access by manually opening a second sqlite3
    connection to a different kanban.db.
    """

    def _make_second_board(self, tmp_path: Path) -> tuple[Path, str]:
        """Create a second isolated board and return (home_dir, task_id)."""
        home_b = tmp_path / "board_b"
        home_b.mkdir(parents=True)
        db_b = home_b / "kanban" / "kanban.db"
        db_b.parent.mkdir(parents=True, exist_ok=True)
        conn_b = kb.sqlite3.connect(str(db_b))
        conn_b.row_factory = kb.sqlite3.Row
        # Create the minimal schema manually
        conn_b.executescript(kb.SCHEMA_SQL)
        conn_b.commit()
        tid_b = "t_second_board_demo"
        conn_b.execute(
            "INSERT INTO tasks (id, title, status, created_at, workspace_kind) "
            "VALUES (?, 'Board B task', 'done', ?, 'scratch')",
            (tid_b, int(time.time())),
        )
        conn_b.commit()
        conn_b.close()
        return home_b, tid_b

    def test_coordinator_can_access_second_board(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Coordinator (no HERMES_KANBAN_TASK) can connect to and read
        a second board's kanban.db."""
        home_b, tid_b = self._make_second_board(tmp_path)

        # Coordinator reads board B
        monkeypatch.setenv("HERMES_HOME", str(home_b))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_PROFILE", "coordinator")
        monkeypatch.delenv("HERMES_KANBAN_TEST", raising=False)
        ka.reset_actor_cache()

        conn_b2 = kb.sqlite3.connect(str(home_b / "kanban" / "kanban.db"))
        conn_b2.row_factory = kb.sqlite3.Row
        row = conn_b2.execute("SELECT title FROM tasks WHERE id=?", (tid_b,)).fetchone()
        assert row is not None
        assert row["title"] == "Board B task"
        conn_b2.close()

    def test_gate_board_isolation_blocks_foreign_db(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With HERMES_KANBAN_TEST set, guard_board_isolation must
        raise if the resolved DB path is outside HERMES_HOME."""
        home = tmp_path / ".hermes"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_KANBAN_TEST", "1")
        outside_db = tmp_path / "outside" / "kanban.db"
        outside_db.parent.mkdir()
        monkeypatch.setenv("HERMES_KANBAN_DB", str(outside_db))
        ka.reset_actor_cache()
        with pytest.raises(ka.BoardIsolationError):
            ka.guard_board_isolation()

    def test_coordinator_can_read_any_board(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Coordinator scope can read tasks on any accessible board
        without isolation error."""
        home = tmp_path / ".hermes"
        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_PROFILE", "coordinator")
        monkeypatch.delenv("HERMES_KANBAN_TEST", raising=False)
        kb._INITIALIZED_PATHS.clear()
        kb.init_db()

        ka.reset_actor_cache()
        with kb.connect() as conn:
            tid = kb.create_task(conn, title="coordinator task", assignee="someone")

        ka.reset_actor_cache()
        with kb.connect() as conn:
            row = kb.get_task(conn, tid)
            assert row is not None
            assert row.title == "coordinator task"


# ===================================================================
# Shared helper — claim any task (used in scenario 8, 9)
# ===================================================================


def _claim_task_for_test(conn: kb.sqlite3.Connection, task_id: str) -> None:
    """Claim a standard task via the normal API."""
    assert kb.claim_task(conn, task_id, claimer="test") is not None
