"""Deprecated ``review-required:`` prefix compatibility tests."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect_closing() as conn:
        yield conn


def test_legacy_review_prefix_never_bypasses_immutable_handoff(board):
    source = kb.create_task(board, title="fix", assignee="coder")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (source,))
    assert kb.claim_task(board, source, claimer="coder")
    assert kb.block_task(board, source, reason="review-required: inspect", kind="needs_input")
    assert board.execute("SELECT COUNT(*) FROM tasks WHERE review_of_task_id=?", (source,)).fetchone()[0] == 0
    event = board.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='deprecated_review_required_prefix'",
        (source,),
    ).fetchone()
    assert event is not None


def test_legacy_prefix_does_not_auto_create_for_non_peer_gate(board):
    source = kb.create_task(board, title="operate", assignee="operator")
    with kb.write_txn(board):
        board.execute("UPDATE tasks SET status='ready' WHERE id=?", (source,))
    assert kb.claim_task(board, source, claimer="operator")
    assert kb.block_task(board, source, reason="review-required: authorization", kind="capability")
    assert board.execute("SELECT COUNT(*) FROM tasks WHERE review_of_task_id=?", (source,)).fetchone()[0] == 0
