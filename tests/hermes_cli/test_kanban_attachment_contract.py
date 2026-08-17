from __future__ import annotations

import base64
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    conn = kb.connect()
    try:
        yield conn, home
    finally:
        conn.close()


def _scratch_task(conn, home, task_id="t_attach"):
    workspace = home / "kanban" / "workspaces" / task_id
    workspace.mkdir(parents=True)
    tid = kb.create_task(conn, title="attachment contract", assignee="worker")
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET id = ?, status = 'running', workspace_kind = 'scratch', "
            "workspace_path = ? WHERE id = ?",
            (task_id, str(workspace), tid),
        )
    return workspace


def test_completion_rejects_canonicalized_out_of_tree_path(board):
    conn, home = board
    workspace = _scratch_task(conn, home)
    outside = home / "outside.txt"
    outside.write_text("not a worker artifact", encoding="utf-8")

    with pytest.raises(kb.ArtifactPreservationError, match="managed worker workspace"):
        kb.complete_task(conn, "t_attach", summary="no", metadata={"artifacts": [f"///{outside}"]})

    assert kb.get_task(conn, "t_attach").status == "running"
    assert kb.list_attachments(conn, "t_attach") == []
    assert workspace.exists()


def test_completion_reconciles_orphan_and_deduplicates_existing_content(board):
    conn, home = board
    workspace = _scratch_task(conn, home)
    attachment_dir = kb.task_attachments_dir("t_attach")
    attachment_dir.mkdir(parents=True)
    orphan = attachment_dir / "evidence.md"
    orphan.write_text("same bytes", encoding="utf-8")
    source = workspace / "evidence.md"
    source.write_text("same bytes", encoding="utf-8")

    metadata = {"artifacts": [str(source)]}
    assert kb.complete_task(conn, "t_attach", summary="stored", metadata=metadata)

    rows = kb.list_attachments(conn, "t_attach")
    assert len(rows) == 1
    assert rows[0].stored_path == str(orphan.resolve())
    assert metadata["artifacts"] == [str(orphan.resolve())]
    assert not (attachment_dir / "evidence (1).md").exists()


def test_completion_collision_uses_shared_name_scheme(board):
    conn, home = board
    workspace = _scratch_task(conn, home)
    attachment_dir = kb.task_attachments_dir("t_attach")
    attachment_dir.mkdir(parents=True)
    (attachment_dir / "report.md").write_text("old", encoding="utf-8")
    source = workspace / "report.md"
    source.write_text("new", encoding="utf-8")

    metadata = {"artifacts": [str(source)]}
    assert kb.complete_task(conn, "t_attach", summary="stored", metadata=metadata)
    names = [row.filename for row in kb.list_attachments(conn, "t_attach")]
    assert names == ["report.md", "report (1).md"]


def test_attach_base64_accepts_wrapped_whitespace(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    (tmp_path / ".hermes").mkdir()
    conn = kb.connect()
    try:
        task_id = kb.create_task(conn, title="base64", assignee="worker")
        payload = base64.b64encode(b"hello wrapped payload").decode()
        wrapped = payload[:5] + "\n  " + payload[5:]
        from tools.kanban_tools import _handle_attach

        result = _handle_attach({"task_id": task_id, "filename": "payload.txt", "content_base64": wrapped})
        assert '"ok": true' in result
        assert kb.list_attachments(conn, task_id)[0].size == len(b"hello wrapped payload")
    finally:
        conn.close()
