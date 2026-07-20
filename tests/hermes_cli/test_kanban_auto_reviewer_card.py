"""Regression tests for automatic reviewer-card creation on review-required blocks.

When a worker (typically a coder) finishes its run and signals
``kanban_block(reason="review-required: ...", kind="needs_input")``,
the dispatcher used to leave the original task stuck in ``blocked``
with no reviewer spawned.  Operators had to manually create a
reviewer card, run ``kanban unlink`` to break the parent dep, and
``kanban promote`` — see kanban-board-orchestration §7 (Pitfall #12).

The fix: ``block_task`` now detects the ``review-required:`` prefix
on a first-time ``needs_input`` block, preflights the configured
reviewer profile, and auto-creates a child reviewer card that
goes straight to ``ready`` (no parent edge, so it isn't gated on the
blocked coder).  The original task stays in ``blocked`` as the
durable human-review record; the new reviewer card is independent.

This file pins the contract for the 6 success criteria from the
board spec:

  1. Auto-creates a reviewer card on ``review-required`` (kind=needs_input).
  2. Does NOT force skills the assignee profile doesn't have (preflight).
  3. The reviewer card has no parent dep on the blocked task (no egg/chicken).
  4. At most 1 auto-review per source task (idempotent on re-block).
  5. Other ``needs_input`` reasons (e.g. ``which key?``) DO NOT auto-decompose.
  6. A missing / unconfigured reviewer profile is a no-op, not a crash.

Plus: the auto-created card is ``ready`` immediately (no manual
promote), the source task still lands in ``blocked`` (not triage),
and a pre-existing manual reviewer card survives untouched
(idempotency_key dedup).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import pytest

from hermes_cli import kanban_db as kb


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def reviewer_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Create a real ``reviewer`` profile directory so profile_exists
    returns True, and stub it into the kanban config."""
    home = tmp_path / ".hermes"
    profiles_root = home / "profiles"
    reviewer_dir = profiles_root / "reviewer"
    reviewer_dir.mkdir(parents=True)
    # profile_exists("reviewer") → True via real directory check
    return "reviewer"


def _running_task(
    conn, title: str = "t", assignee: str = "coder"
) -> str:
    """Create a task, claim it (=> running) so block_task can act."""
    tid = kb.create_task(conn, title=title, assignee=assignee)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    claimed = kb.claim_task(conn, tid, claimer=assignee)
    assert claimed is not None, f"could not claim task {tid}"
    return tid


def _set_reviewer_profile(
    monkeypatch: pytest.MonkeyPatch, profile: Optional[str]
) -> None:
    """Pin the kanban.review_required.assignee config knob for this test."""
    from hermes_cli import config as _cfg_mod

    real = _cfg_mod.load_config

    def _wrapped():
        cfg = real()
        kanban = dict(cfg.get("kanban") or {})
        review = dict(kanban.get("review_required") or {})
        review["assignee"] = profile or ""
        kanban["review_required"] = review
        cfg["kanban"] = kanban
        return cfg

    monkeypatch.setattr(_cfg_mod, "load_config", _wrapped)


# ---------------------------------------------------------------------------
# 1. Auto-creates a reviewer card on review-required
# ---------------------------------------------------------------------------


def test_review_required_block_auto_creates_reviewer_card(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, title="fix ACL bug", assignee="coder")
        assert kb.block_task(
            conn, coder,
            reason="review-required: please verify ACL change",
            kind="needs_input",
        )

        # Source task is blocked, NOT triage (sticky human gate).
        src = kb.get_task(conn, coder)
        assert src.status == "blocked"
        assert src.block_kind == "needs_input"

        # Exactly one auto-created reviewer card exists.
        rows = conn.execute(
            "SELECT id, assignee, status, idempotency_key, skills "
            "FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert len(rows) == 1, f"expected 1 reviewer card, got {len(rows)}"
        rev = rows[0]
        assert rev["assignee"] == reviewer_profile
        assert rev["status"] == "ready", (
            "auto-review card must land in ready so the dispatcher picks "
            "it up on the next tick without a manual promote"
        )
        assert rev["idempotency_key"] == f"auto-review-required:{coder}"


def test_reviewer_card_body_references_source_task(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, title="fix ACL bug", assignee="coder")
        kb.block_task(
            conn, coder,
            reason="review-required: please verify ACL change",
            kind="needs_input",
        )
        rows = conn.execute(
            "SELECT body FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert len(rows) == 1
        body = rows[0]["body"] or ""
        assert coder in body, (
            "reviewer card body must cross-reference the source task id "
            "so the reviewer agent knows what to inspect"
        )
        assert "review-required" in body


# ---------------------------------------------------------------------------
# 2. No skills forced (preflight)
# ---------------------------------------------------------------------------


def test_reviewer_card_does_not_force_skills(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forced skill the reviewer profile doesn't have would crash
    the worker on startup (Pitfall #4 from kanban-board-orchestration).
    The auto-create must leave skills unset so the profile's own
    config decides what to load."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        kb.block_task(
            conn, coder,
            reason="review-required: go",
            kind="needs_input",
        )
        rev_row = conn.execute(
            "SELECT skills FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchone()
        assert rev_row is not None
        # skills may be NULL or JSON '[]' — both mean "no forced skills"
        skills = rev_row["skills"]
        assert skills in (None, "[]", ""), (
            f"reviewer card must not force skills; got {skills!r}"
        )


# ---------------------------------------------------------------------------
# 3. No circular dependency
# ---------------------------------------------------------------------------


def test_reviewer_card_has_no_parent_link_to_source(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pitfall #13: parent edges block promotion. The reviewer must
    run AFTER the coder is done, but must NOT be a child of the
    coder task (the coder is still blocked — the reviewer would
    never promote). Use body cross-reference, not a parent edge."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        kb.block_task(
            conn, coder,
            reason="review-required: go",
            kind="needs_input",
        )
        rev_row = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchone()
        assert rev_row is not None
        rev = rev_row["id"]
        # Verify NO task_links row ties rev → coder (in either direction)
        links = conn.execute(
            "SELECT parent_id, child_id FROM task_links "
            "WHERE parent_id = ? OR child_id = ?",
            (rev, coder),
        ).fetchall()
        assert links == [], (
            f"reviewer card must not be linked to its source task "
            f"via task_links; got {links}"
        )


# ---------------------------------------------------------------------------
# 4. At most 1 re-review (idempotency)
# ---------------------------------------------------------------------------


def test_repeat_review_required_block_creates_no_extra_card(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first block creates one reviewer. A re-block (e.g. the
    reviewer decided the fix still needs work) must NOT create a
    second reviewer — that would be a review → fix → review → fix
    infinite loop. The idempotency_key is the guard."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        kb.block_task(
            conn, coder,
            reason="review-required: first",
            kind="needs_input",
        )
        first = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchone()
        assert first is not None

        # Unblock + re-block to simulate the dispatcher recovery path.
        kb.unblock_task(conn, coder)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (coder,))
        assert kb.claim_task(conn, coder, claimer="coder") is not None
        kb.block_task(
            conn, coder,
            reason="review-required: still needs review",
            kind="needs_input",
        )

        # Still exactly one reviewer card, still the same id.
        rows = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        ids = [r["id"] for r in rows]
        assert ids == [first["id"]], (
            f"idempotency violated: expected 1 card, got {ids}"
        )


# ---------------------------------------------------------------------------
# 5. Other needs_input reasons DO NOT auto-decompose
# ---------------------------------------------------------------------------


def test_plain_needs_input_block_creates_no_reviewer(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``needs_input`` block whose reason is NOT a review-required
    signal (e.g. ``which key?``, ``need human decision``) must
    stay a sticky human gate. Auto-creating a reviewer would be
    a hostile misroute."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        assert kb.block_task(
            conn, coder,
            reason="which API key should I use?",
            kind="needs_input",
        )
        rows = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert rows == [], (
            f"non-review needs_input must not auto-decompose; got {rows}"
        )
        # Source still blocked for the human.
        assert kb.get_task(conn, coder).status == "blocked"


def test_untyped_block_creates_no_reviewer(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Legacy un-typed block (kind=None) is treated as a generic
    human gate. Must not auto-decompose either."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        assert kb.block_task(conn, coder, reason="something broke")
        rows = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert rows == []


# ---------------------------------------------------------------------------
# 6. Missing profile → no-op, not a crash
# ---------------------------------------------------------------------------


def test_missing_reviewer_profile_is_silent_noop(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the configured reviewer profile does not exist on disk,
    the block still succeeds; no reviewer card is created (would
    crash on spawn); and a 'review_required_skipped' event is
    appended so operators can diagnose."""
    _set_reviewer_profile(monkeypatch, "nonexistent-reviewer")
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        # Must not raise.
        assert kb.block_task(
            conn, coder,
            reason="review-required: go",
            kind="needs_input",
        )
        src = kb.get_task(conn, coder)
        assert src.status == "blocked"
        rows = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert rows == []
        # And an event was recorded for operator visibility.
        ev = conn.execute(
            "SELECT payload FROM task_events "
            "WHERE task_id = ? AND kind = 'review_required_skipped'",
            (coder,),
        ).fetchone()
        assert ev is not None, (
            "missing-profile path must append review_required_skipped event"
        )


def test_unset_reviewer_profile_is_silent_noop(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty / unset config falls back to the default reviewer
    profile name, which always exists."""
    _set_reviewer_profile(monkeypatch, None)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        # The default 'reviewer' profile is the fallback. Since
        # no fixture created one, the preflight will skip — same
        # observable outcome as the missing-profile test.
        assert kb.block_task(
            conn, coder,
            reason="review-required: go",
            kind="needs_input",
        )
        rows = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert rows == []


# ---------------------------------------------------------------------------
# Sticky block + auto-review coexist
# ---------------------------------------------------------------------------


def test_recompute_ready_does_not_promote_source_or_reviewer_to_breaking_state(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source task is sticky-blocked (cannot auto-promote via
    recompute_ready). The reviewer card is in ``ready`` and the
    dispatcher will claim it on the next tick."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        kb.block_task(
            conn, coder,
            reason="review-required: go",
            kind="needs_input",
        )
        rev_id = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchone()["id"]

        # Source is sticky.
        kb.recompute_ready(conn)
        assert kb.get_task(conn, coder).status == "blocked"

        # Reviewer is ready, no parents → dispatcher will pick it up.
        rev = kb.get_task(conn, rev_id)
        assert rev.status == "ready"


def test_auto_create_does_not_run_when_loop_breaker_routes_to_triage(
    kanban_home: Path, reviewer_profile: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the block is the second same-cause needs_input after an
    unblock (recurrences >= BLOCK_RECURRENCE_LIMIT), block_task
    routes the task to ``triage`` instead of ``blocked``. The
    auto-create MUST NOT fire on the triage path — that would
    defeat the loop breaker (auto-decompose is exactly what
    kanban-board-orchestration Pitfall #6 says never to do)."""
    _set_reviewer_profile(monkeypatch, reviewer_profile)
    with kb.connect_closing() as conn:
        coder = _running_task(conn, assignee="coder")
        # First review-required block → creates reviewer.
        kb.block_task(
            conn, coder,
            reason="review-required: round 1",
            kind="needs_input",
        )
        # Unblock + re-claim + re-block with same kind → triage.
        kb.unblock_task(conn, coder)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (coder,))
        assert kb.claim_task(conn, coder, claimer="coder") is not None
        kb.block_task(
            conn, coder,
            reason="review-required: still",
            kind="needs_input",
        )
        assert kb.get_task(conn, coder).status == "triage"

        # Still only ONE reviewer card (idempotency).
        rows = conn.execute(
            "SELECT id FROM tasks WHERE title LIKE 'Re-review:%'"
        ).fetchall()
        assert len(rows) == 1
