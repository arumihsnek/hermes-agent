"""Closed artifact-versioned peer-review workflow contracts.

Covers the 8 RED items from Task 3 plus adversarial tests for:
- Claimed-review cleanup (atomic claim/run closure on complete)
- Replay immutability (completed reviews never reopen)
- Full producer -> review -> correction -> re-review -> original integration
- ACCEPT updates source artifact generation and wakes integration predicates
- NEEDS_CHANGES creates one tied correction and preserves integration sleep
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _handoff(source="source", ref="abc123def456", generation=1):
    return {
        "handoff_version": 1,
        "producer_task_id": source,
        "producer_profile": "coder",
        "artifact_ref": ref,
        "artifact_generation": generation,
        "workspace": {"kind": "dir", "path": "/tmp/project"},
        "scope": {"changed_files": ["x.py"], "acceptance_matrix": []},
        "verification": {"commands": ["pytest"], "results": ["passed"]},
        "known_risks": [],
    }


def _claim_review(conn, review_id, claimer="reviewer"):
    """Claim a review task (status review -> running) with a run entry."""
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status='running', claim_lock=?, claim_expires=?, "
            "  current_run_id=COALESCE(current_run_id, -1) WHERE id=?",
            (claimer, 9999999999, review_id),
        )
        run_cur = conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, started_at) "
            "VALUES (?, ?, 'running', ?)",
            (review_id, claimer, int(__import__("time").time())),
        )
        conn.execute(
            "UPDATE tasks SET current_run_id=? WHERE id=?",
            (run_cur.lastrowid, review_id),
        )
    return review_id


# ---------------------------------------------------------------------------
# RED 1: Review requires a complete immutable handoff
# ---------------------------------------------------------------------------


def test_review_requires_complete_immutable_handoff(board):
    source = kb.create_task(board, title="implement", assignee="coder")
    assert kb.create_review_task(board, source, handoff={"artifact_ref": "x"}) is None
    assert board.execute(
        "SELECT id FROM tasks WHERE review_of_task_id=?", (source,)
    ).fetchall() == []


def test_review_rejects_invalid_handoff_fields(board):
    source = kb.create_task(board, title="implement", assignee="coder")
    # Missing required handoff_version
    incomplete = {
        "producer_task_id": source,
        "artifact_ref": "x",
        "artifact_generation": 1,
        "workspace": {"kind": "dir", "path": "/tmp/x"},
    }
    assert kb.create_review_task(board, source, handoff=incomplete) is None


def test_review_rejects_mismatched_producer(board):
    source = kb.create_task(board, title="implement", assignee="coder")
    h = _handoff(source='wrong-task', ref='abc1234', generation=1)
    assert kb.create_review_task(board, source, handoff=h) is None


# ---------------------------------------------------------------------------
# RED 2: Exactly one active review per (source, generation, ref)
# ---------------------------------------------------------------------------


def test_review_is_idempotent_by_artifact_generation_and_ref(board):
    source = kb.create_task(board, title="implement", assignee="coder")
    handoff = _handoff(source)
    first = kb.create_review_task(board, source, handoff=handoff, reviewer_profile="reviewer")
    second = kb.create_review_task(board, source, handoff=handoff, reviewer_profile="reviewer")
    assert first == second
    assert board.execute(
        "SELECT COUNT(*) FROM tasks WHERE review_of_task_id=?", (source,)
    ).fetchone()[0] == 1
    newer = _handoff(ref='def4567', generation=2)
    assert kb.create_review_task(board, source, handoff=newer) != first


def test_new_generation_creates_new_review_after_completed_review(board):
    """A completed review for gen 1 does NOT block a new review for gen 2."""
    source = kb.create_task(board, title="implement", assignee="coder")
    review1 = kb.create_review_task(
        board, source, handoff=_handoff(source, generation=1), reviewer_profile="reviewer"
    )
    assert review1 is not None
    assert kb.complete_review_task(board, review1, verdict="ACCEPT")
    review2 = kb.create_review_task(
        board, source, handoff=_handoff(source, generation=2), reviewer_profile="reviewer"
    )
    assert review2 is not None
    assert review2 != review1


# ---------------------------------------------------------------------------
# RED 3: ACCEPT atomically records verdict and wakes matching integration
# ---------------------------------------------------------------------------


def test_accept_persists_verdict_and_routes_only_matching_integration(board):
    source = kb.create_task(board, title="implement", assignee="coder")
    review = kb.create_review_task(
        board, source, handoff=_handoff(source), reviewer_profile="reviewer"
    )
    integration = kb.create_task(board, title="integrate", assignee="integrator")
    kb.link_tasks(
        board, source, integration,
        required_outcomes=["accept"], required_artifact_generation=1,
    )
    assert kb.complete_review_task(board, review, verdict="ACCEPT", evidence=["pytest"])
    review_row = board.execute(
        "SELECT verdict, review_payload FROM tasks WHERE id=?", (review,)
    ).fetchone()
    assert review_row["verdict"] == "ACCEPT"
    assert board.execute(
        "SELECT outcome FROM tasks WHERE id=?", (source,)
    ).fetchone()[0] == "accept"
    assert kb.get_task(board, integration).status == "ready"


def test_accept_updates_source_artifact_generation(board):
    """ACCEPT must propagate the review generation as the source's
    artifact_generation so downstream integration edges see the correct
    generation."""
    source = kb.create_task(board, title="implement", assignee="coder")
    review = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=3),
        reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(board, review, verdict="ACCEPT")
    src = kb.get_task(board, source)
    assert src.artifact_generation == 3, (
        f"source artifact_generation should be 3, got {src.artifact_generation}"
    )


def test_accept_of_correction_wakes_original_integration_predicates(board):
    """Full chain: producer -> review -> NEEDS_CHANGES -> correction ->
    re-review -> ACCEPT -> original integration wakes."""
    source = kb.create_task(board, title="feature", assignee="coder")

    # Set up integration edge that requires accept from source
    integration = kb.create_task(board, title="deploy", assignee="deployer")
    kb.link_tasks(
        board, source, integration,
        required_outcomes=["accept"], required_artifact_generation=2,
    )

    # --- Review 1: NEEDS_CHANGES ---
    review1 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(
        board, review1, verdict="NEEDS_CHANGES",
        blocking_findings=["missing error handling"],
    )

    # Source is NOT done - it's needs_changes/gate peer_review
    src_after = kb.get_task(board, source)
    assert src_after.outcome == "needs_changes"
    assert src_after.status != "done"

    # Integration stays asleep
    assert kb.get_task(board, integration).status != "ready"

    # A correction task was created
    correction_rows = board.execute(
        "SELECT id, title FROM tasks WHERE title LIKE 'Correct:%'"
    ).fetchall()
    assert len(correction_rows) == 1

    # --- Re-review after correction with generation 2 ---
    review2 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='def5678', generation=2),
        reviewer_profile="reviewer",
    )
    assert review2 is not None
    assert review2 != review1

    assert kb.complete_review_task(board, review2, verdict="ACCEPT")

    # Source is now done
    final_src = kb.get_task(board, source)
    assert final_src.status == "done"
    assert final_src.outcome == "accept"
    assert final_src.artifact_generation == 2

    # Integration wakes because required_outcomes=["accept"] is satisfied
    assert kb.get_task(board, integration).status == "ready"


# ---------------------------------------------------------------------------
# RED 4: NEEDS_CHANGES creates one remediation task
# ---------------------------------------------------------------------------


def test_needs_changes_creates_correction_task(board):
    source = kb.create_task(board, title="feature", assignee="coder")
    review = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(
        board, review, verdict="NEEDS_CHANGES",
        blocking_findings=["missing tests"],
    )

    corrections = board.execute(
        "SELECT id, title, assignee FROM tasks WHERE title LIKE 'Correct:%'"
    ).fetchall()
    assert len(corrections) == 1
    assert corrections[0]["assignee"] == "coder"

    # Repeating same verdict does NOT create a second correction
    # (idempotency key guards it)
    review2 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert review2 == review  # same existing review => no new correction
    assert board.execute(
        "SELECT COUNT(*) FROM tasks WHERE title LIKE 'Correct:%'"
    ).fetchone()[0] == 1


def test_needs_changes_does_not_wake_integration(board):
    """Integration edges stay asleep when verdict is NEEDS_CHANGES."""
    source = kb.create_task(board, title="feature", assignee="coder")
    integration = kb.create_task(board, title="deploy", assignee="deployer")
    kb.link_tasks(
        board, source, integration,
        required_outcomes=["accept"], required_artifact_generation=1,
    )
    review = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(board, review, verdict="NEEDS_CHANGES")
    assert kb.get_task(board, integration).status != "ready"


# ---------------------------------------------------------------------------
# RED 5: Corrected artifact increments generation and permits new review
# ---------------------------------------------------------------------------


def test_correction_generation_increment(board):
    source = kb.create_task(board, title="feature", assignee="coder")

    # Review 1: gen 1 -> NEEDS_CHANGES
    review1 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(board, review1, verdict="NEEDS_CHANGES")

    # Source artifact generation should be set to 1
    src = kb.get_task(board, source)
    assert src.artifact_generation == 1

    # Review 2: gen 2 - permitted because generation is different
    review2 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='def5678', generation=2),
        reviewer_profile="reviewer",
    )
    assert review2 is not None and review2 != review1

    # Same generation 2 with same ref returns existing
    dup = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='def5678', generation=2),
        reviewer_profile="reviewer",
    )
    assert dup == review2
    assert board.execute(
        "SELECT COUNT(*) FROM tasks WHERE review_of_task_id=?", (source,)
    ).fetchone()[0] == 2  # 2 distinct reviews


# ---------------------------------------------------------------------------
# RED 6: INSUFFICIENT_EVIDENCE routes to producer without re-run
# ---------------------------------------------------------------------------


def test_insufficient_evidence_routes_to_producer(board):
    source = kb.create_task(board, title="feature", assignee="coder")
    review = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(
        board, review, verdict="INSUFFICIENT_EVIDENCE",
        blocking_findings=["no test evidence provided"],
    )
    src = kb.get_task(board, source)
    assert src.outcome == "insufficient_evidence"
    # Source gate should be peer_review (not human_decision)
    assert src.gate_type == "peer_review"


# ---------------------------------------------------------------------------
# RED 7: Non-peer gates never create reviewer cards
# ---------------------------------------------------------------------------


def test_non_peer_gate_never_creates_review(board):
    source = kb.create_task(board, title="operate", assignee="operator")
    kb.set_task_gate(board, source, "human_decision", {"reason": "approval"})
    assert kb.create_review_task(
        board, source, handoff=_handoff(source, ref="other"),
        reviewer_profile="reviewer",
    ) is None


@pytest.mark.parametrize("gate", ["human_decision", "external_event", "capability", "clarification", "dependency"])
def test_any_non_peer_gate_rejects_review(board, gate):
    source = kb.create_task(board, title="test", assignee="worker")
    kb.set_task_gate(board, source, gate, {"reason": "test"})
    assert kb.create_review_task(
        board, source, handoff=_handoff(source), reviewer_profile="reviewer",
    ) is None


# ---------------------------------------------------------------------------
# RED 8: Cycle limit routes to human_decision
# ---------------------------------------------------------------------------


def test_generation_limit_routes_to_human_decision(board, monkeypatch):
    source = kb.create_task(board, title="feature", assignee="coder")
    monkeypatch.setattr(
        "hermes_cli.config.load_config",
        lambda: {"kanban": {"review_required": {"max_generations": 3}}},
    )
    # Generation 4 exceeds limit of 3
    assert kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=4),
        reviewer_profile="reviewer",
    ) is None
    src = kb.get_task(board, source)
    assert src.gate_type == "human_decision"
    limit_event = board.execute(
        "SELECT 1 FROM task_events WHERE task_id=? AND kind='review_generation_limit'",
        (source,),
    ).fetchone()
    assert limit_event is not None


# ---------------------------------------------------------------------------
# Adversarial: claimed review cleanup (atomic claim/run closure)
# ---------------------------------------------------------------------------


def test_completed_review_closes_claim_and_run(board):
    """complete_review_task must atomically clear claim_lock and close
    the task's current run, so a completed review cannot be reopened."""
    source = kb.create_task(board, title="implement", assignee="coder")
    review = kb.create_review_task(
        board, source, handoff=_handoff(source), reviewer_profile="reviewer",
    )
    _claim_review(board, review)

    # Before complete: has a current_run_id and claim_lock
    pre = board.execute(
        "SELECT claim_lock, current_run_id FROM tasks WHERE id=?",
        (review,),
    ).fetchone()
    assert pre["claim_lock"] is not None
    assert pre["current_run_id"] is not None

    assert kb.complete_review_task(board, review, verdict="ACCEPT")

    # Claim state is cleared
    post = board.execute(
        "SELECT claim_lock, claim_expires, worker_pid, current_run_id "
        "FROM tasks WHERE id=?",
        (review,),
    ).fetchone()
    assert post["claim_lock"] is None
    assert post["claim_expires"] is None
    assert post["worker_pid"] is None
    assert post["current_run_id"] is None

    # Run is closed
    run = board.execute(
        "SELECT status, outcome, ended_at FROM task_runs "
        "WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (review,),
    ).fetchone()
    assert run is not None
    assert run["status"] == "completed"
    assert run["ended_at"] is not None


# ---------------------------------------------------------------------------
# Adversarial: replay immutability
# ---------------------------------------------------------------------------


def test_completed_review_cannot_be_reopened(board):
    """A completed immutable handoff remains terminal on both completion
    replay and create-review replay."""
    source = kb.create_task(board, title="implement", assignee="coder")
    handoff = _handoff(source)
    review = kb.create_review_task(
        board, source, handoff=handoff, reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(board, review, verdict="ACCEPT")
    # Second completion must return False.
    assert not kb.complete_review_task(board, review, verdict="ACCEPT")
    # Re-submitting the same immutable handoff must return the audit row
    # without changing its terminal lifecycle state.
    assert kb.create_review_task(
        board, source, handoff=handoff, reviewer_profile="reviewer",
    ) == review
    assert kb.get_task(board, review).status == "done"


def test_archived_review_cannot_be_completed(board):
    """An archived review must return False from complete_review_task."""
    source = kb.create_task(board, title="implement", assignee="coder")
    review = kb.create_review_task(
        board, source, handoff=_handoff(source), reviewer_profile="reviewer",
    )
    assert kb.archive_task(board, review)
    assert not kb.complete_review_task(board, review, verdict="ACCEPT")


def test_nonexistent_review_completes_false(board):
    """A non-existent review task returns False (no crash)."""
    assert not kb.complete_review_task(board, "t_nonexistent", verdict="ACCEPT")


def test_review_without_review_of_task_id_cannot_complete(board):
    """A task that is not a review (no review_of_task_id) cannot complete."""
    tid = kb.create_task(board, title="normal", assignee="worker")
    assert not kb.complete_review_task(board, tid, verdict="ACCEPT")


# ---------------------------------------------------------------------------
# Adversarial: outcome contract preserved
# ---------------------------------------------------------------------------


def test_kanban_complete_outcome_contract(board):
    """The kanban_complete outcome field works independently of review
    verdicts — a normal task can complete with any valid outcome."""
    # succeeded is the default
    tid = kb.create_task(board, title="independent", assignee="worker")
    claimed = kb.claim_task(board, tid, claimer="worker")
    assert claimed is not None
    assert kb.complete_task(board, tid, outcome="succeeded", summary="done")
    task = kb.get_task(board, tid)
    assert task.status == "done"
    assert task.outcome == "succeeded"

    # needs_changes is valid for non-review tasks too
    tid2 = kb.create_task(board, title="independent2", assignee="worker")
    kb.claim_task(board, tid2, claimer="worker")
    assert kb.complete_task(board, tid2, outcome="needs_changes", summary="needs work")
    t2 = kb.get_task(board, tid2)
    assert t2.status == "done"
    assert t2.outcome == "needs_changes"

    # failed is valid
    tid3 = kb.create_task(board, title="independent3", assignee="worker")
    kb.claim_task(board, tid3, claimer="worker")
    assert kb.complete_task(board, tid3, outcome="failed", summary="failed")
    t3 = kb.get_task(board, tid3)
    assert t3.status == "done"
    assert t3.outcome == "failed"


# ---------------------------------------------------------------------------
# Adversarial: dependency-hardening preserved (high-level smoke)
# ---------------------------------------------------------------------------


def test_dependency_gate_still_rejects_claim_without_parent_done(board):
    """Unchanged from Task 1/2: a dependency gate on a parent that is
    not yet done prevents claiming."""
    parent = kb.create_task(board, title="parent", assignee="worker")
    child = kb.create_task(board, title="child", assignee="worker")
    kb.link_tasks(board, parent, child, required_outcomes=["accept"])
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (child,))
    # Parent is still running/ready -> child can't be claimed
    assert kb.claim_task(board, child) is None


def test_dependency_wait_preserved_after_review_workflow(board):
    """A task waiting on a specific outcome from the source task
    must still wake when the source reaches that outcome via review
    ACCEPT."""
    source = kb.create_task(board, title="feature", assignee="coder")
    waiter = kb.create_task(board, title="release", assignee="releaser")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (waiter,))
    kb.block_task(
        board, waiter, reason="wait for accept", kind="dependency",
        wait_for=[{"task_id": source, "required_outcomes": ["accept"]}],
    )

    # Produce and accept the review
    review = kb.create_review_task(
        board, source, handoff=_handoff(source), reviewer_profile="reviewer",
    )
    assert kb.complete_review_task(board, review, verdict="ACCEPT")

    # Waiter should be woken (now ready)
    woken = kb.get_task(board, waiter)
    assert woken is not None
    # After accept + recompute_ready, dependency gate should be cleared
    assert woken.status in ("ready", "todo"), (
        f"waiter should be promoted, got status={woken.status}"
    )


# ---------------------------------------------------------------------------
# Full end-to-end: producer -> review -> correction -> re-review -> accept
# ---------------------------------------------------------------------------


def test_full_review_workflow_correction_cycle(board):
    """The complete producer->review->correction->re-review->accept
    cycle: each step must produce the expected state transitions."""
    source = kb.create_task(board, title="auth module", assignee="coder")
    integration = kb.create_task(board, title="merge", assignee="integrator")
    kb.link_tasks(
        board, source, integration,
        required_outcomes=["accept"], required_artifact_generation=2,
    )

    # Step 1: Producer completes with handoff gen 1
    # (simulated via create_review_task from producer's kanban_complete)
    review1 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='abc1234', generation=1),
        reviewer_profile="reviewer",
    )
    assert review1 is not None

    # Step 2: Review 1 -> NEEDS_CHANGES
    assert kb.complete_review_task(
        board, review1, verdict="NEEDS_CHANGES",
        blocking_findings=["missing validation"],
    )
    src = kb.get_task(board, source)
    assert src.outcome == "needs_changes"
    assert src.status != "done"

    # Verify no integration wake
    assert kb.get_task(board, integration).status == "todo"

    # Step 3: Correction creates a task for the original producer
    correct_rows = board.execute(
        "SELECT id, title FROM tasks WHERE title LIKE 'Correct:%'"
    ).fetchall()
    assert len(correct_rows) == 1

    # Step 4: Producer fixes and submits gen 2
    review2 = kb.create_review_task(
        board, source,
        handoff=_handoff(source, ref='def5678', generation=2),
        reviewer_profile="reviewer",
    )
    assert review2 is not None and review2 != review1

    # Step 5: Re-review accepts
    assert kb.complete_review_task(
        board, review2, verdict="ACCEPT",
        evidence=["all tests pass", "validation added"],
    )

    # Step 6: Source is done with correct generation
    final = kb.get_task(board, source)
    assert final.status == "done"
    assert final.outcome == "accept"
    assert final.artifact_generation == 2

    # Step 7: Integration wakes (meets required_artifact_generation=2)
    integ = kb.get_task(board, integration)
    assert integ.status == "ready", (
        f"Integration should be ready, got {integ.status}"
    )

    # Step 8: Replay immutability — second complete on review2 returns False
    assert not kb.complete_review_task(board, review2, verdict="ACCEPT")

    # Step 9: Same verdict on review1 also returns False (already done)
    assert not kb.complete_review_task(board, review1, verdict="NEEDS_CHANGES")


# ===========================================================================
# artifact_ref must be a SHA-256 hash or git commit hash (plan §3.3)
# ===========================================================================


class TestArtifactRefImmutability:
    """plan §3.3 requires artifact_ref to be a sha256 hash or git commit."""

    VALID_SHA256 = "a" * 64  # 64 hex chars = valid SHA-256
    VALID_SHORT_COMMIT = "a1b2c3d"  # 7 hex chars = valid short commit
    VALID_LONG_COMMIT = "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0"  # 40 hex = full commit

    def test_accepts_sha256_hash(self, board):
        """A valid 64-char hex string must be accepted as artifact_ref."""
        source = kb.create_task(board, title="impl", assignee="coder")
        handoff = _handoff(source, ref=self.VALID_SHA256, generation=1)
        review = kb.create_review_task(
            board, source, handoff=handoff, reviewer_profile="reviewer",
        )
        assert review is not None, "valid SHA-256 ref should be accepted"

    def test_accepts_short_commit_hash(self, board):
        """A valid 7-char hex commit hash must be accepted."""
        source = kb.create_task(board, title="impl", assignee="coder")
        handoff = _handoff(source, ref=self.VALID_SHORT_COMMIT, generation=1)
        review = kb.create_review_task(
            board, source, handoff=handoff, reviewer_profile="reviewer",
        )
        assert review is not None, "valid short commit hash should be accepted"

    def test_accepts_long_commit_hash(self, board):
        """A valid 40-char hex commit hash must be accepted."""
        source = kb.create_task(board, title="impl", assignee="coder")
        handoff = _handoff(source, ref=self.VALID_LONG_COMMIT, generation=1)
        review = kb.create_review_task(
            board, source, handoff=handoff, reviewer_profile="reviewer",
        )
        assert review is not None, "valid long commit hash should be accepted"

    def test_rejects_empty_ref(self, board):
        """Empty artifact_ref must be rejected."""
        source = kb.create_task(board, title="impl", assignee="coder")
        handoff = _handoff(source, ref="", generation=1)
        review = kb.create_review_task(
            board, source, handoff=handoff, reviewer_profile="reviewer",
        )
        assert review is None, "empty ref must be rejected"

    def test_rejects_arbitrary_non_hash_string(self, board):
        """A random non-hex string must be rejected as artifact_ref."""
        source = kb.create_task(board, title="impl", assignee="coder")
        handoff = _handoff(source, ref="just-a-random-string-not-a-hash", generation=1)
        review = kb.create_review_task(
            board, source, handoff=handoff, reviewer_profile="reviewer",
        )
        assert review is None, "non-hash string must be rejected"

    def test_rejects_short_hex_string(self, board):
        """A 5-char hex string is too short for a commit hash — must be rejected."""
        source = kb.create_task(board, title="impl", assignee="coder")
        handoff = _handoff(source, ref="abc12", generation=1)
        review = kb.create_review_task(
            board, source, handoff=handoff, reviewer_profile="reviewer",
        )
        assert review is None, "5-char hex must be rejected (too short for commit)"
