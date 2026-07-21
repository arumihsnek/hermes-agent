"""``review-required:`` worker handoff routing tests."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import profiles


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn


def test_review_required_needs_input_routes_to_review_and_creates_card_idempotently(board, monkeypatch):
    monkeypatch.setattr(profiles, "profile_exists", lambda profile: profile == "reviewer")
    source = kb.create_task(board, title="fix", assignee="coder")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (source,))
    assert kb.claim_task(board, source, claimer="coder")
    assert kb.block_task(board, source, reason="review-required: inspect", kind="needs_input")
    assert kb.get_task(board, source).status == "review"
    reviewer = board.execute(
        "SELECT id FROM tasks WHERE idempotency_key=?", (f"auto-review-required:{source}",)
    ).fetchone()
    assert reviewer is not None

    with kb.write_txn(board):
        board.execute(
            "UPDATE tasks SET status='ready', gate_type=NULL, gate_payload=NULL WHERE id=?",
            (source,),
        )
    assert kb.claim_task(board, source, claimer="coder")
    assert kb.block_task(board, source, reason="review-required: inspect", kind="needs_input")
    assert kb.get_task(board, source).status == "review"
    assert board.execute(
        "SELECT COUNT(*) FROM tasks WHERE idempotency_key=?", (f"auto-review-required:{source}",)
    ).fetchone()[0] == 1


def test_review_requiredness_needs_input_remains_blocked_without_card(board, monkeypatch):
    monkeypatch.setattr(profiles, "profile_exists", lambda profile: profile == "reviewer")
    source = kb.create_task(board, title="fix", assignee="coder")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (source,))
    assert kb.claim_task(board, source, claimer="coder")
    assert kb.block_task(board, source, reason="review-requiredness: inspect", kind="needs_input")
    assert kb.get_task(board, source).status == "blocked"
    assert board.execute(
        "SELECT COUNT(*) FROM tasks WHERE idempotency_key=?", (f"auto-review-required:{source}",)
    ).fetchone()[0] == 0


def test_legacy_prefix_does_not_auto_create_for_non_peer_gate(board):
    source = kb.create_task(board, title="operate", assignee="operator")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (source,))
    assert kb.claim_task(board, source, claimer="operator")
    assert kb.block_task(board, source, reason="review-required: authorization", kind="capability")
    assert kb.get_task(board, source).status == "blocked"
    assert board.execute(
        "SELECT COUNT(*) FROM tasks WHERE idempotency_key=?", (f"auto-review-required:{source}",)
    ).fetchone()[0] == 0
