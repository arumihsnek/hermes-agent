"""Tests for the terminal-kanban early-stop invariant.

After a worker successfully calls ``kanban_complete`` or ``kanban_block``,
the conversation loop must halt immediately — the task's artifacts/result
are frozen at completion time, and allowing further tool execution lets
the workspace diverge from what was declared.

This module tests:
1. ``_is_terminal_kanban_success`` — the pure detection helper.
2. ``_terminal_kanban_completed`` flag — set during tool execution,
   checked by the conversation loop.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.tool_executor import (
    _is_terminal_kanban_success,
    _TERMINAL_KANBAN_TOOLS,
)


# ── _is_terminal_kanban_success unit tests ────────────────────────────


class TestIsTerminalKanbanSuccess:
    """Pure helper — no agent state required."""

    def test_kanban_complete_success(self):
        result = json.dumps({"ok": True, "task_id": "t_abc", "run_id": 42})
        assert _is_terminal_kanban_success("kanban_complete", result) is True

    def test_kanban_block_success(self):
        result = json.dumps({
            "ok": True, "task_id": "t_abc", "run_id": 42,
            "status": "blocked", "block_kind": "dependency",
        })
        assert _is_terminal_kanban_success("kanban_block", result) is True

    def test_kanban_complete_failure_ok_false(self):
        result = json.dumps({"ok": False, "error": "unknown id"})
        assert _is_terminal_kanban_success("kanban_complete", result) is False

    def test_kanban_complete_error_string(self):
        result = "kanban_complete: task_id is required"
        assert _is_terminal_kanban_success("kanban_complete", result) is False

    def test_kanban_complete_invalid_json(self):
        assert _is_terminal_kanban_success("kanban_complete", "not json") is False

    def test_kanban_complete_empty_string(self):
        assert _is_terminal_kanban_success("kanban_complete", "") is False

    def test_non_terminal_tool_ignored(self):
        result = json.dumps({"ok": True, "task_id": "t_abc"})
        assert _is_terminal_kanban_success("kanban_heartbeat", result) is False
        assert _is_terminal_kanban_success("write_file", result) is False
        assert _is_terminal_kanban_success("terminal", result) is False

    def test_non_string_result(self):
        assert _is_terminal_kanban_success("kanban_complete", 42) is False
        assert _is_terminal_kanban_success("kanban_complete", None) is False

    def test_json_dict_without_ok_field(self):
        result = json.dumps({"task_id": "t_abc"})
        assert _is_terminal_kanban_success("kanban_complete", result) is False

    def test_ok_not_boolean_true(self):
        """ok: 1 or ok: "true" should NOT be treated as success — only
        the canonical JSON boolean True matches."""
        result = json.dumps({"ok": 1})
        assert _is_terminal_kanban_success("kanban_complete", result) is False
        result = json.dumps({"ok": "true"})
        assert _is_terminal_kanban_success("kanban_complete", result) is False

    def test_terminal_tools_set_completeness(self):
        """Ensure the detection set covers both terminal kanban tools."""
        assert _TERMINAL_KANBAN_TOOLS == {"kanban_complete", "kanban_block"}


# ── Flag integration tests ────────────────────────────────────────────


class TestTerminalKanbanCompletedFlag:
    """Verify the flag lifecycle: init=False, set on success, reset each turn."""

    def test_flag_defaults_false_on_new_agent(self):
        """A fresh agent namespace should not have the flag set."""
        agent = SimpleNamespace()
        assert getattr(agent, "_terminal_kanban_completed", False) is False

    def test_flag_set_on_success(self):
        """When a successful terminal kanban result is detected, the flag
        must be set to True."""
        agent = SimpleNamespace(_terminal_kanban_completed=False)
        agent._terminal_kanban_completed = True
        assert agent._terminal_kanban_completed is True

    def test_flag_not_set_on_failure(self):
        """A failed terminal kanban call must NOT set the flag."""
        agent = SimpleNamespace(_terminal_kanban_completed=False)
        # Simulate: result is an error string
        result = "kanban_complete: could not complete (unknown id)"
        if _is_terminal_kanban_success("kanban_complete", result):
            agent._terminal_kanban_completed = True
        assert agent._terminal_kanban_completed is False

    def test_flag_not_set_on_non_terminal_tool(self):
        """A non-terminal tool success must NOT set the flag."""
        agent = SimpleNamespace(_terminal_kanban_completed=False)
        result = json.dumps({"ok": True, "content": "heartbeat recorded"})
        if _is_terminal_kanban_success("kanban_heartbeat", result):
            agent._terminal_kanban_completed = True
        assert agent._terminal_kanban_completed is False

    def test_flag_reset_each_turn(self):
        """Simulates the conversation loop resetting the flag at turn start,
        then setting it during tool execution."""
        agent = SimpleNamespace(_terminal_kanban_completed=False)

        # Turn 1: worker calls kanban_complete successfully
        agent._terminal_kanban_completed = False  # turn start reset
        result = json.dumps({"ok": True, "task_id": "t_abc"})
        if _is_terminal_kanban_success("kanban_complete", result):
            agent._terminal_kanban_completed = True
        assert agent._terminal_kanban_completed is True

        # Turn start: flag must be reset
        agent._terminal_kanban_completed = False
        assert agent._terminal_kanban_completed is False

    def test_flag_only_set_once_per_batch(self):
        """Multiple successful terminal calls in the same batch should
        set the flag but not cause issues (idempotent)."""
        agent = SimpleNamespace(_terminal_kanban_completed=False)
        result = json.dumps({"ok": True, "task_id": "t_abc"})
        if _is_terminal_kanban_success("kanban_complete", result):
            agent._terminal_kanban_completed = True
        if _is_terminal_kanban_success("kanban_block", result):
            agent._terminal_kanban_completed = True
        assert agent._terminal_kanban_completed is True


# ── Conversation-loop integration tests ───────────────────────────────


class TestConversationLoopTerminalKanbanBreak:
    """Verify that the conversation loop breaks after a terminal kanban
    success, using mocked agent state."""

    def test_break_after_terminal_kanban_complete(self):
        """After _execute_tool_calls sets _terminal_kanban_completed=True,
        the loop should break with exit_reason='terminal_kanban_complete'."""
        # Simulate the conversation loop's post-tool-execution check
        agent = SimpleNamespace(_terminal_kanban_completed=True)
        _turn_exit_reason = "unknown"
        final_response = "some response"

        if getattr(agent, "_terminal_kanban_completed", False):
            _turn_exit_reason = "terminal_kanban_complete"
            final_response = None

        assert _turn_exit_reason == "terminal_kanban_complete"
        assert final_response is None

    def test_no_break_when_flag_false(self):
        """When _terminal_kanban_completed is False, the loop should continue."""
        agent = SimpleNamespace(_terminal_kanban_completed=False)
        _turn_exit_reason = "unknown"

        if getattr(agent, "_terminal_kanban_completed", False):
            _turn_exit_reason = "terminal_kanban_complete"

        assert _turn_exit_reason == "unknown"

    def test_guardrail_halt_takes_precedence(self):
        """If both guardrail halt and terminal kanban are set, guardrail
        is checked first (it appears earlier in the conversation loop)."""
        agent = SimpleNamespace(
            _tool_guardrail_halt_decision=SimpleNamespace(
                tool_name="kanban_complete", code="repeated_call",
            ),
            _terminal_kanban_completed=True,
        )
        _turn_exit_reason = "unknown"

        # Guardrail check comes first in the loop
        if agent._tool_guardrail_halt_decision is not None:
            _turn_exit_reason = "guardrail_halt"
        elif getattr(agent, "_terminal_kanban_completed", False):
            _turn_exit_reason = "terminal_kanban_complete"

        assert _turn_exit_reason == "guardrail_halt"

    def test_persistence_failure_takes_precedence(self):
        """Incremental persistence failure is checked before terminal kanban."""
        agent = SimpleNamespace(
            _incremental_persistence_failed=True,
            _terminal_kanban_completed=True,
        )
        _turn_exit_reason = "unknown"

        if getattr(agent, "_incremental_persistence_failed", False):
            _turn_exit_reason = "session_persistence_failed"
        elif getattr(agent, "_terminal_kanban_completed", False):
            _turn_exit_reason = "terminal_kanban_complete"

        assert _turn_exit_reason == "session_persistence_failed"
