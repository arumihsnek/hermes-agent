"""Scope and persistence tests for protected instruction-file write approvals."""

from __future__ import annotations

import json

import pytest

from tools import file_tools
from tools import protected_write_approval as approvals


@pytest.fixture
def ledger_home(tmp_path, monkeypatch):
    monkeypatch.setattr(approvals, "_approval_home", lambda: tmp_path)
    return tmp_path


def _digest(path, operation="write", intent="candidate content"):
    return approvals.protected_instruction_intent_digest(
        operation=operation, paths=[str(path)], intent=intent
    )


def test_grant_is_durable_exact_scope_and_single_use(ledger_home, tmp_path):
    path = tmp_path / "AGENTS.md"
    digest = _digest(path)
    approval_id = approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        actor="operator@example.test",
    )

    ledger = json.loads((ledger_home / approvals._LEDGER_FILENAME).read_text())
    assert ledger["version"] == approvals._SCHEMA_VERSION
    assert ledger["approvals"][0]["approval_id"] == approval_id
    assert (ledger_home / approvals._LEDGER_FILENAME).stat().st_mode & 0o077 == 0

    assert approvals.consume_protected_instruction_write(
        task_id="task-1", paths=[str(path)], operation="write", intent_digest=digest
    ) is True
    assert approvals.consume_protected_instruction_write(
        task_id="task-1", paths=[str(path)], operation="write", intent_digest=digest
    ) is False
    record = approvals.list_protected_instruction_approvals()[0]
    assert record["status"] == "consumed"
    assert record["consumed_by"] == "file-tools"


def test_scope_mismatch_does_not_consume_matching_grant(ledger_home, tmp_path):
    path = tmp_path / "AGENTS.md"
    digest = _digest(path)
    approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        actor="operator",
    )

    assert approvals.consume_protected_instruction_write(
        task_id="task-2", paths=[str(path)], operation="write", intent_digest=digest
    ) is False
    assert approvals.consume_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=_digest(path, intent="different content"),
    ) is False
    assert approvals.consume_protected_instruction_write(
        task_id="task-1", paths=[str(path)], operation="write", intent_digest=digest
    ) is True


def test_revision_bound_grant_rejects_changed_revision(ledger_home, tmp_path):
    path = tmp_path / "SOUL.md"
    digest = _digest(path)
    old_revision = "a" * 64
    approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        revision_digest=old_revision,
        actor="operator",
    )

    assert approvals.consume_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        revision_digest="b" * 64,
    ) is False
    assert approvals.consume_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        revision_digest=old_revision,
    ) is True


def test_expired_grant_fails_closed(ledger_home, tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    digest = _digest(path)
    now = {"value": 100.0}
    monkeypatch.setattr(approvals.time, "time", lambda: now["value"])
    approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        actor="operator",
        ttl_seconds=1,
    )
    now["value"] = 102.0

    assert approvals.consume_protected_instruction_write(
        task_id="task-1", paths=[str(path)], operation="write", intent_digest=digest
    ) is False
    assert approvals.list_protected_instruction_approvals()[0]["status"] == "expired"


def test_corrupt_ledger_fails_closed(ledger_home, tmp_path):
    path = tmp_path / approvals._LEDGER_FILENAME
    path.write_text('{"version": 1, "approvals": ["not-a-record"]}')

    with pytest.raises(approvals.ProtectedWriteApprovalStoreError):
        approvals.list_protected_instruction_approvals()


def test_malformed_active_record_fails_closed(ledger_home, tmp_path):
    target = tmp_path / "AGENTS.md"
    digest = _digest(target)
    path = ledger_home / approvals._LEDGER_FILENAME
    path.write_text(json.dumps({
        "version": approvals._SCHEMA_VERSION,
        "approvals": [{
            "approval_id": "approval-1",
            "task_id": "task-1",
            "paths": [str(target.resolve())],
            "operation": "write",
            "intent_digest": digest,
            "revision_digest": None,
            "actor": "operator",
            "created_at": 100.0,
            "expires_at": 200.0,
            "status": "active",
            "uses_remaining": True,
        }],
    }))

    with pytest.raises(approvals.ProtectedWriteApprovalStoreError):
        approvals.consume_protected_instruction_write(
            task_id="task-1", paths=[str(target)], operation="write", intent_digest=digest
        )


def test_file_gate_rejects_unrelated_protected_write(ledger_home, tmp_path, monkeypatch):
    approved_path = tmp_path / "AGENTS.md"
    unrelated_path = tmp_path / "other" / "AGENTS.md"
    content = "Candidate-owned instructions\n"
    approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(approved_path)],
        operation="write",
        intent_digest=_digest(approved_path, intent=content),
        actor="operator",
    )
    monkeypatch.setattr(file_tools, "_protected_instruction_config", lambda: (True, []))
    monkeypatch.setattr(
        file_tools,
        "_protected_instruction_reason",
        lambda *_args, **_kwargs: "AGENTS.md",
    )

    result = file_tools._check_protected_instruction_write(
        [str(unrelated_path)], "task-1", operation="write", intent=content
    )
    assert result is not None
    assert approvals.list_protected_instruction_approvals()[0]["status"] == "active"


def test_timeout_is_rejected_without_creating_consent(ledger_home, tmp_path, monkeypatch):
    from tools import approval as command_approval
    from tools import terminal_tool

    path = tmp_path / "AGENTS.md"
    monkeypatch.setattr(command_approval, "_gateway_notify_cbs", {})
    monkeypatch.setattr(terminal_tool, "_get_approval_callback", lambda: object())
    monkeypatch.setattr(
        command_approval,
        "prompt_dangerous_approval",
        lambda *_args, **_kwargs: "timeout",
    )
    monkeypatch.setattr(
        file_tools,
        "_consume_protected_write_approval",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        file_tools,
        "_protected_instruction_reason",
        lambda *_args, **_kwargs: "AGENTS.md",
    )

    result = file_tools._request_protected_instruction_approval(
        ["AGENTS.md"],
        "task-1",
        paths=[str(path)],
        operation="write",
        intent="candidate content",
    )
    assert result is not None
    assert "timed out" in result
    assert approvals.list_protected_instruction_approvals() == []


def test_write_file_tool_applies_preapproved_fixture_edit(ledger_home, tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    content = "Candidate fixture only\n"
    approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=_digest(path, intent=content),
        actor="operator",
    )
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_WORKSPACE", raising=False)

    result = json.loads(file_tools.write_file_tool(str(path), content, task_id="task-1"))
    assert not result.get("error")
    assert path.read_text() == content
    assert approvals.list_protected_instruction_approvals()[0]["status"] == "consumed"


def test_file_gate_consumes_prior_grant_without_prompt(ledger_home, tmp_path, monkeypatch):
    path = tmp_path / "AGENTS.md"
    content = "Candidate-owned instructions\n"
    digest = _digest(path, intent=content)
    approvals.grant_protected_instruction_write(
        task_id="task-1",
        paths=[str(path)],
        operation="write",
        intent_digest=digest,
        actor="operator",
    )
    monkeypatch.setattr(file_tools, "_protected_instruction_config", lambda: (True, []))
    monkeypatch.setattr(
        file_tools,
        "_protected_instruction_reason",
        lambda *_args, **_kwargs: "AGENTS.md",
    )

    assert file_tools._check_protected_instruction_write(
        [str(path)], "task-1", operation="write", intent=content
    ) is None

    # The grant was consumed. A retry with the same intent cannot silently
    # become a second write authorization; it must return to the normal gate.
    second = file_tools._check_protected_instruction_write(
        [str(path)], "task-1", operation="write", intent=content
    )
    assert second is not None
    assert approvals.list_protected_instruction_approvals()[0]["status"] == "consumed"
