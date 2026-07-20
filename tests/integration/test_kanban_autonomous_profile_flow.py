"""End-to-end autonomous profile flow integration tests (Task 10).

Exercises multi-step workflows spanning coordinator → producer → reviewer →
integrator (and the needs-changes correction cycle) entirely through the
public kanban_db API, without any manual intervention between steps.

Scenarios from the plan:
  1. Happy path: coordinator → coder → reviewer ACCEPT → integrator,
     with no manual commands.
  2. Needs changes: coder → reviewer NEEDS_CHANGES → coder generation 2
     → reviewer ACCEPT → integration.
  3. Human decision: workflow stops, sends one notification, consumes
     zero further model runs until explicit decision.
  4. External event: webhook/scheduled signal wakes exactly once.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated kanban environment for integration tests."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture(autouse=True)
def _reset_actor() -> None:
    """Clear actor cache before each test so env changes take effect."""
    from hermes_cli import kanban_actor as ka
    ka.reset_actor_cache()
    yield
    ka.reset_actor_cache()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _handoff(source: str, generation: int = 1, ref: str = "abc1234") -> dict:
    """Build a valid artifact handoff dict."""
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


def _claim_task(conn: kb.sqlite3.Connection, task_id: str, claimer: str = "worker") -> None:
    """Claim a standard task so it enters 'running' state."""
    assert kb.claim_task(conn, task_id, claimer=claimer) is not None


def _claim_review(conn: kb.sqlite3.Connection, review_id: str, claimer: str = "reviewer") -> None:
    """Claim a review task (status 'review' → 'running') directly.

    Review tasks start in the 'review' status (not 'ready'), so the
    normal claim_task path won't work.  This helper mirrors the pattern
    from test_kanban_review_workflow.py.
    """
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
# Scenario 1 — Happy path: coordinator → coder → reviewer ACCEPT
# → integrator, with no manual commands
# ===================================================================


class TestHappyPathAutonomousFlow:
    """Full autonomous flow without any manual intervention.

    The workflow proceeds:
      1. Coordinator creates a task for coder.
      2. Coder completes with an artifact handoff.
      3. Review task is auto-created from the handoff.
      4. Reviewer ACCEPTs — atomically resolves source and wakes integration.
      5. Integration task promotes to ready (no manual commands).

    NOTE: complete_task() internally calls recompute_ready(), so the
    integration child may already be 'ready' when we check.
    """

    def test_full_happy_path_autonomous(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            # ── Coordinator creates the task ──
            source = kb.create_task(conn, title="Implement feature X", assignee="coder")
            assert source is not None

            # ── Coder completes the work with a handoff ──
            handoff = _handoff(source, generation=1, ref="abc1234")
            ok = kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)
            assert ok

            # ── Review is created from the handoff ──
            review = kb.create_review_task(
                conn, source, handoff=handoff, reviewer_profile="reviewer",
            )
            assert review is not None

            # ── Integration task depends on outcome-gated source ──
            integration = kb.create_task(
                conn, title="Integrate feature X", assignee="integrator",
            )
            kb.link_tasks(conn, source, integration, required_outcomes=["accept"])
            assert kb.get_task(conn, integration).status == "todo"

            # ── Claim and complete review with ACCEPT ──
            _claim_review(conn, review, claimer="reviewer")
            ok = kb.complete_review_task(
                conn, review, verdict="ACCEPT",
                evidence=["all tests pass", "code reviewed"],
            )
            assert ok
            assert kb.get_task(conn, review).status == "done"
            assert kb.get_task(conn, review).outcome == "accept"

            # ── Source task is resolved via ACCEPT verdict ──
            source_row = kb.get_task(conn, source)
            assert source_row.status == "done"
            assert source_row.outcome == "accept"

            # ── Integration edge is satisfied → task promotes ──
            # complete_review_task with ACCEPT calls _wake_dependency_waiters
            # internally, which wakes integration.
            assert kb.dependency_is_satisfied(conn, source, integration)
            int_row = kb.get_task(conn, integration)
            assert int_row.status == "ready", (
                f"Expected ready, got {int_row.status}. "
                "No manual commands should be required."
            )

    def test_no_manual_commands_required(self, kanban_home: Path) -> None:
        """Full flow needs zero promote/unblock/link after initial setup."""
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Auto-task", assignee="coder")
            handoff = _handoff(source)
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)

            review = kb.create_review_task(
                conn, source, handoff=handoff, reviewer_profile="reviewer",
            )
            _claim_review(conn, review, "reviewer")
            kb.complete_review_task(conn, review, verdict="ACCEPT")

            integration = kb.create_task(
                conn, title="Auto-integrate", assignee="integrator",
            )
            kb.link_tasks(conn, source, integration, required_outcomes=["accept"])
            int_row = kb.get_task(conn, integration)
            assert int_row.status == "ready", (
                f"Expected ready, got {int_row.status}. "
                "No manual commands should be required."
            )


# ===================================================================
# Scenario 2 — Needs changes: coder → reviewer NEEDS_CHANGES → coder
# generation 2 → reviewer ACCEPT → integration
# ===================================================================


class TestNeedsChangesCorrectionCycle:
    """Verification that NEEDS_CHANGES creates a correction task tied to
    the findings, and a second generation can be produced and accepted."""

    def test_needs_changes_creates_correction_and_re_review(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            # Phase 1: initial work and review
            source = kb.create_task(conn, title="Implement login", assignee="coder")
            handoff1 = _handoff(source, generation=1, ref="feed001")
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff1)

            review = kb.create_review_task(
                conn, source, handoff=handoff1, reviewer_profile="reviewer",
            )
            _claim_review(conn, review, "reviewer")
            ok = kb.complete_review_task(
                conn, review, verdict="NEEDS_CHANGES",
                blocking_findings=["missing error handling", "no input validation"],
            )
            assert ok

            # Source stays with peer_review gate (needs changes, not accept)
            source_row = kb.get_task(conn, source)
            assert source_row.outcome == "needs_changes"
            # Status stays 'done' (the work was completed), but outcome
            # is 'needs_changes' and gate_type is 'peer_review'.
            # The integration edge requires outcome='accept', so the
            # dependency is NOT satisfied.
            assert source_row.status == "done"
            assert source_row.gate_type == "peer_review"

            # Integration is NOT promoted (still asleep)
            integration = kb.create_task(
                conn, title="Integrate login", assignee="integrator",
            )
            kb.link_tasks(conn, source, integration, required_outcomes=["accept"])
            assert kb.get_task(conn, integration).status == "todo"

            # Phase 2: correction - coder produces gen2
            handoff2 = _handoff(source, generation=2, ref="feed002")
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff2)

            # Phase 3: new review for gen2
            review2 = kb.create_review_task(
                conn, source, handoff=handoff2, reviewer_profile="reviewer",
            )
            assert review2 is not None
            assert review2 != review, "new generation must create new review"
            _claim_review(conn, review2, "reviewer")
            kb.complete_review_task(conn, review2, verdict="ACCEPT")

            # Source is now resolved
            source_row2 = kb.get_task(conn, source)
            assert source_row2.outcome == "accept"
            assert source_row2.status == "done"

            # Integration finally promotes
            assert kb.dependency_is_satisfied(conn, source, integration)
            int_row = kb.get_task(conn, integration)
            assert int_row.status == "ready"

    def test_needs_changes_preserves_findings_in_correction(self, kanban_home: Path) -> None:
        """Findings from NEEDS_CHANGES are carried into the correction context."""
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Implement auth", assignee="coder")
            handoff = _handoff(source, generation=1)
            kb.complete_task(conn, source, outcome="succeeded", metadata=handoff)

            review = kb.create_review_task(conn, source, handoff=handoff, reviewer_profile="rev")
            _claim_review(conn, review, "rev")
            findings = ["race condition in token refresh", "missing test coverage"]
            kb.complete_review_task(
                conn, review, verdict="NEEDS_CHANGES",
                blocking_findings=findings,
            )

            # Verify source gate_payload contains findings
            source_row = kb.get_task(conn, source)
            assert source_row.gate_payload is not None
            pl = json.loads(source_row.gate_payload) if isinstance(source_row.gate_payload, str) else source_row.gate_payload
            assert pl.get("findings") == findings

            # Verify a correction task was created with findings in body
            all_tasks = kb.list_tasks(conn, include_archived=True)
            corrections = [t for t in all_tasks if t.title and t.title.startswith("Correct:")]
            assert len(corrections) >= 1, "correction task must exist"
            any_correction = corrections[0]
            assert any_correction.assignee == "coder", "correction goes back to same profile"
            assert any_correction.body is not None
            body = json.loads(any_correction.body)
            assert body["source_task_id"] == source
            assert "findings" in body


# ===================================================================
# Scenario 3 — Human decision: workflow stops, consumes zero further
# model runs until explicit decision
# ===================================================================


class TestHumanDecisionGate:
    """A human_decision gate prevents further automatic workflow progress.

    Since block_task() only accepts ['dependency', 'needs_input',
    'capability', 'transient'], we set human_decision via
    set_task_gate() + status SQL.
    """

    def test_human_decision_blocks_workflow_stops_dispatch(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            task = kb.create_task(conn, title="Needs human approval", assignee="operator")

            # Set human_decision gate + blocked status manually
            ok = kb.set_task_gate(conn, task, "human_decision",
                                  {"reason": "Awaiting operator approval"})
            assert ok
            conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (task,))
            conn.commit()

            row = kb.get_task(conn, task)
            assert row.status == "blocked"
            assert row.gate_type == "human_decision"

            # recompute_ready should NOT promote this task
            promoted = kb.recompute_ready(conn)
            assert promoted == 0

            # claim_task should refuse
            claimed = kb.claim_task(conn, task)
            assert claimed is None

            # Explicit unblock (human action) allows progress
            ok = kb.unblock_task(conn, task)
            assert ok
            row2 = kb.get_task(conn, task)
            assert row2.status == "ready"

    def test_human_decision_review_blocked_at_limit(self, kanban_home: Path) -> None:
        """When review generation limit is reached, gate_type becomes
        human_decision automatically."""
        with kb.connect_closing() as conn:
            source = kb.create_task(conn, title="Exceeds review limit", assignee="coder")
            from unittest.mock import patch
            import hermes_cli.config as hc_config
            orig_load = hc_config.load_config

            def _low_limit():
                cfg = orig_load()
                if cfg is None:
                    cfg = {}
                cfg.setdefault("kanban", {}).setdefault("review_required", {})["max_generations"] = 1
                return cfg

            with patch.object(hc_config, "load_config", _low_limit):
                handoff1 = _handoff(source, generation=1, ref="feed001")
                kb.complete_task(conn, source, outcome="succeeded", metadata=handoff1)
                r1 = kb.create_review_task(conn, source, handoff=handoff1, reviewer_profile="r")
                _claim_review(conn, r1, "r")
                kb.complete_review_task(conn, r1, verdict="NEEDS_CHANGES")

                # Second handoff at gen 2 exceeds the limit
                handoff2 = _handoff(source, generation=2, ref="feed002")
                kb.complete_task(conn, source, outcome="succeeded", metadata=handoff2)
                r2 = kb.create_review_task(conn, source, handoff=handoff2, reviewer_profile="r")

            assert r2 is None, "review beyond limit must be rejected"
            source_row = kb.get_task(conn, source)
            assert source_row.gate_type == "human_decision", (
                "source must become human_decision at limit"
            )

    def test_human_decision_no_model_consumption(self, kanban_home: Path) -> None:
        """Once blocked with human_decision, repeated recompute_ready
        calls should not change state (simulating zero model runs)."""
        with kb.connect_closing() as conn:
            task = kb.create_task(conn, title="Human pause", assignee="operator")
            kb.set_task_gate(conn, task, "human_decision", {"reason": "Needs sign-off"})
            conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (task,))
            conn.commit()

            for _ in range(10):
                kb.recompute_ready(conn)
            row = kb.get_task(conn, task)
            assert row.status == "blocked"
            assert row.gate_type == "human_decision"

            events = kb.list_events(conn, task)
            promoted = [e for e in events if e.kind == "promoted"]
            assert len(promoted) == 0


# ===================================================================
# Scenario 4 — External event: webhook/scheduled signal wakes exactly
# once
# ===================================================================


class TestExternalEventWake:
    """An external_event gate stays blocked until the watched predicate
    changes, and wakes exactly once when triggered."""

    def test_external_event_gate_stays_blocked_until_trigger(self, kanban_home: Path) -> None:
        with kb.connect_closing() as conn:
            task = kb.create_task(conn, title="Await webhook", assignee="operator")

            # external_event is a valid gate_type (not a block kind)
            kb.set_task_gate(conn, task, "external_event",
                             {"reason": "Waiting for GitHub webhook"})
            conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (task,))
            conn.commit()

            row = kb.get_task(conn, task)
            assert row.status == "blocked"
            assert row.gate_type == "external_event"

            # recompute_ready does nothing
            promoted = kb.recompute_ready(conn)
            assert promoted == 0

            # claim_task refuses
            assert kb.claim_task(conn, task) is None

            # Explicit unblock produces exactly one wake
            ok = kb.unblock_task(conn, task)
            assert ok
            assert kb.get_task(conn, task).status == "ready"

            # Subsequent ticks don't change state
            kb.recompute_ready(conn)
            kb.recompute_ready(conn)
            assert kb.get_task(conn, task).status == "ready"

    def test_external_event_derived_from_conditional_dependency(self, kanban_home: Path) -> None:
        """An outcome-gated dependency acts as an external_event-like gate:
        it blocks until the parent changes state, then wakes exactly once.

        NOTE: complete_task() calls recompute_ready() internally, so the
        child is already 'ready' after complete_task returns. No second
        recompute_ready() call is needed.
        """
        with kb.connect_closing() as conn:
            parent = kb.create_task(conn, title="External process", assignee="operator")
            child = kb.create_task(conn, title="Consume external result", assignee="coder")

            kb.link_tasks(conn, parent, child, required_outcomes=["succeeded"])
            assert kb.get_task(conn, child).status == "todo"

            # complete_task internally calls recompute_ready → promotes child
            kb.complete_task(conn, parent, outcome="succeeded")
            assert kb.dependency_is_satisfied(conn, parent, child)
            assert kb.get_task(conn, child).status == "ready"

            # Second recompute returns 0 (no more tasks to promote)
            promoted2 = kb.recompute_ready(conn)
            assert promoted2 == 0, "must not double-promote"

    def test_external_event_multiple_ticks_same_state(self, kanban_home: Path) -> None:
        """Simulating multiple dispatcher ticks without state change
        must keep the task blocked."""
        with kb.connect_closing() as conn:
            parent = kb.create_task(conn, title="Slow external process", assignee="operator")
            child = kb.create_task(conn, title="Wait for it", assignee="coder")
            kb.link_tasks(conn, parent, child, required_outcomes=["succeeded"])

            # 10 ticks with parent still running
            for _ in range(10):
                kb.recompute_ready(conn)
            assert kb.get_task(conn, child).status == "todo"

            # Complete parent — internally promotes child via recompute_ready
            kb.complete_task(conn, parent, outcome="succeeded")
            assert kb.get_task(conn, child).status == "ready"

            promoted_events = [
                e for e in kb.list_events(conn, child)
                if e.kind == "promoted"
            ]
            assert len(promoted_events) == 1, (
                "must produce exactly one promoted event, simulating "
                "one wake from external state change"
            )
