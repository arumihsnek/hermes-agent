"""Regression tests for Kanban workspace isolation guard (S1)."""
import os
import json
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock
import pytest


def _setup_kanban_env(workspace: Path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
    monkeypatch.setenv("TERMINAL_CWD", str(workspace))


class TestFileToolsWorkspaceIsolation:
    @pytest.fixture
    def workspace_and_outside(self, tmp_path):
        workspace = tmp_path / "workspace"
        outside = tmp_path / "outside"
        workspace.mkdir()
        outside.mkdir()
        (workspace / "target.py").write_text("ORIGINAL\n")
        (outside / "target.py").write_text("OUTSIDE_ORIGINAL\n")
        return workspace, outside

    def test_write_inside_workspace_succeeds(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import write_file_tool
        with patch("tools.file_tools._get_file_ops") as mock_get:
            mock_ops = MagicMock()
            result_obj = MagicMock()
            result_obj.to_dict.return_value = {
                "status": "ok",
                "path": str(workspace / "target.py"),
                "bytes": 7,
            }
            mock_ops.write_file.return_value = result_obj
            mock_get.return_value = mock_ops
            result = json.loads(write_file_tool("target.py", "NEW_CONTENT\n"))
            assert result["status"] == "ok"
            mock_ops.write_file.assert_called_once()

    def test_write_outside_workspace_fails_closed(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import write_file_tool
        outside_target = outside / "target.py"
        result = json.loads(write_file_tool(str(outside_target), "EVIL\n"))
        assert "error" in result
        assert "outside the assigned Kanban workspace" in result["error"]
        assert str(workspace) in result["error"]

    def test_write_relative_outside_workspace_fails(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import write_file_tool
        outside_target = outside / "target.py"
        rel_path = os.path.relpath(str(outside_target), str(workspace))
        result = json.loads(write_file_tool(rel_path, "EVIL\n"))
        assert "error" in result
        assert "outside the assigned Kanban workspace" in result["error"]

    def test_read_outside_workspace_allowed(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import read_file_tool
        with patch("tools.file_tools._get_file_ops") as mock_get:
            mock_ops = MagicMock()
            result_obj = MagicMock()
            result_obj.content = "OUTSIDE_CONTENT\n"
            result_obj.total_lines = 1
            result_obj.to_dict.return_value = {
                "content": "OUTSIDE_CONTENT\n",
                "total_lines": 1,
                "truncated": False,
            }
            mock_ops.read_file.return_value = result_obj
            mock_get.return_value = mock_ops
            outside_target = outside / "target.py"
            result = json.loads(read_file_tool(str(outside_target)))
            assert result["content"] == "OUTSIDE_CONTENT\n"

    def test_non_kanban_worker_unaffected(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
        monkeypatch.setenv("TERMINAL_CWD", str(workspace))
        from tools.file_tools import write_file_tool
        with patch("tools.file_tools._get_file_ops") as mock_get:
            mock_ops = MagicMock()
            result_obj = MagicMock()
            result_obj.to_dict.return_value = {"status": "ok", "path": "/tmp/test.py", "bytes": 7}
            mock_ops.write_file.return_value = result_obj
            mock_get.return_value = mock_ops
            result = json.loads(write_file_tool("/tmp/test.py", "NEW_CONTENT\n"))
            assert result["status"] == "ok"
            mock_ops.write_file.assert_called_once()

    def test_kanban_task_set_but_no_workspace_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.delenv("HERMES_KANBAN_WORKSPACE", raising=False)
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        from tools.file_tools import write_file_tool
        result = json.loads(write_file_tool("/tmp/test.py", "NEW_CONTENT\n"))
        assert "error" in result
        assert "cannot resolve or validate its assigned workspace" in result["error"]
        assert "HERMES_KANBAN_WORKSPACE" in result["error"]

    def test_kanban_workspace_relative_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "relative/path")
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        from tools.file_tools import write_file_tool
        result = json.loads(write_file_tool("/tmp/test.py", "NEW_CONTENT\n"))
        assert "error" in result
        assert "cannot resolve or validate its assigned workspace" in result["error"]
        assert "HERMES_KANBAN_WORKSPACE" in result["error"]

    def test_kanban_workspace_nonexistent_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path / "nonexistent"))
        monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
        from tools.file_tools import write_file_tool
        result = json.loads(write_file_tool("/tmp/test.py", "NEW_CONTENT\n"))
        assert "error" in result
        assert "cannot resolve or validate its assigned workspace" in result["error"]
        assert "HERMES_KANBAN_WORKSPACE" in result["error"]

    def test_patch_inside_workspace_succeeds(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import patch_tool
        with patch("tools.file_tools._get_file_ops") as mock_get:
            mock_ops = MagicMock()
            result_obj = MagicMock()
            result_obj.to_dict.return_value = {"success": True, "diff": "--- a\n+++ b"}
            mock_ops.patch_replace.return_value = result_obj
            mock_get.return_value = mock_ops
            result = json.loads(patch_tool(
                mode="replace",
                path="target.py",
                old_string="ORIGINAL\n",
                new_string="PATCHED\n",
            ))
            assert result["success"] is True
            mock_ops.patch_replace.assert_called_once()

    def test_patch_outside_workspace_fails_closed(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import patch_tool
        outside_target = outside / "target.py"
        result = json.loads(patch_tool(
            mode="replace",
            path=str(outside_target),
            old_string="OUTSIDE_ORIGINAL\n",
            new_string="EVIL\n",
        ))
        assert "error" in result
        assert "outside the assigned Kanban workspace" in result["error"]


class TestTerminalWorkspaceIsolation:
    @pytest.fixture
    def workspace_and_outside(self, tmp_path):
        workspace = tmp_path / "workspace"
        outside = tmp_path / "outside"
        workspace.mkdir()
        outside.mkdir()
        return workspace, outside

    def _setup_terminal_env(self, workspace: Path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))

    def test_terminal_write_absolute_outside_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        outside_file = outside / "output.txt"
        result = _check_terminal_workspace_boundary(f"echo hello > {outside_file}")
        assert result is not None
        assert result["approved"] is False
        assert "outside its workspace" in result["message"]
        assert "filesystem write via redirection" in result["description"]

    def test_terminal_write_inside_workspace_allowed(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        inside_file = workspace / "output.txt"
        result = _check_terminal_workspace_boundary(f"echo hello > {inside_file}")
        assert result is None

    def test_terminal_pip_install_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("pip install requests")
        assert result is not None
        assert result["approved"] is False
        assert "pip install" in result["description"]
        assert "package managers that mutate system state" in result["message"]

    def test_terminal_npm_install_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("npm install lodash")
        assert result is not None
        assert result["approved"] is False
        assert "npm install" in result["description"]

    def test_terminal_apt_install_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("apt install curl")
        assert result is not None
        assert result["approved"] is False
        assert "apt install" in result["description"]

    def test_terminal_cp_mv_rsync_to_absolute_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        outside_file = outside / "target.txt"
        for cmd in [f"cp source.txt {outside_file}", f"mv source.txt {outside_file}",
                    f"rsync -a source.txt {outside_file}"]:
            result = _check_terminal_workspace_boundary(cmd)
            assert result is not None, f"Command should be blocked: {cmd}"
            assert result["approved"] is False
            assert "outside its workspace" in result["message"]

    def test_terminal_dd_to_absolute_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("dd if=/dev/zero of=/tmp/output bs=1k count=1")
        assert result is not None
        assert result["approved"] is False
        assert "dd" in result["description"]

    def test_terminal_tee_to_absolute_blocked(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        outside_file = outside / "output.txt"
        result = _check_terminal_workspace_boundary(f"echo hello | tee {outside_file}")
        assert result is not None
        assert result["approved"] is False
        assert "tee" in result["description"]

    def test_terminal_non_kanban_unaffected(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(workspace))
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("pip install requests")
        assert result is None

    def test_terminal_workspace_unset_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.delenv("HERMES_KANBAN_WORKSPACE", raising=False)
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("echo hello")
        assert result is not None
        assert result["approved"] is False
        assert "not declared" in result["description"].lower()

    def test_terminal_workspace_relative_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", "relative/path")
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("echo hello")
        assert result is not None
        assert result["approved"] is False
        assert "path is relative" in result["description"].lower()

    def test_terminal_workspace_missing_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HERMES_KANBAN_TASK", "test-task-123")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", str(tmp_path / "nonexistent"))
        from tools.approval import _check_terminal_workspace_boundary
        result = _check_terminal_workspace_boundary("echo hello")
        assert result is not None
        assert result["approved"] is False
        assert "does not exist" in result["message"]

    def test_terminal_read_commands_allowed(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        self._setup_terminal_env(workspace, monkeypatch)
        from tools.approval import _check_terminal_workspace_boundary
        for cmd in ["cat /etc/passwd", "ls -la /", "head -5 /var/log/syslog", "grep pattern /some/file"]:
            result = _check_terminal_workspace_boundary(cmd)
            assert result is None, f"Read command should be allowed: {cmd}"


class TestWorkspaceIsolationIntegration:
    @pytest.fixture
    def workspace_and_outside(self, tmp_path):
        workspace = tmp_path / "workspace"
        outside = tmp_path / "outside"
        workspace.mkdir()
        outside.mkdir()
        return workspace, outside

    def test_full_workflow_write_then_patch_inside_workspace(self, tmp_path, monkeypatch):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import write_file_tool, patch_tool
        with patch("tools.file_tools._get_file_ops") as mock_get:
            mock_ops = MagicMock()
            write_result = MagicMock()
            write_result.to_dict.return_value = {"status": "ok", "path": str(workspace / "test.py"), "bytes": 10}
            patch_result = MagicMock()
            patch_result.to_dict.return_value = {"success": True, "diff": "--- a\n+++ b"}
            mock_ops.write_file.return_value = write_result
            mock_ops.patch_replace.return_value = patch_result
            mock_get.return_value = mock_ops
            result = json.loads(write_file_tool("test.py", "content\n"))
            assert result["status"] == "ok"
            result = json.loads(patch_tool(
                mode="replace", path="test.py", old_string="content\n", new_string="new_content\n"
            ))
            assert result["success"] is True

    def test_cross_profile_guard_still_works(self, workspace_and_outside, monkeypatch):
        workspace, outside = workspace_and_outside
        _setup_kanban_env(workspace, monkeypatch)
        from tools.file_tools import write_file_tool
        with patch("tools.file_tools._check_cross_profile_path", return_value="cross-profile warning"):
            with patch("tools.file_tools._get_file_ops") as mock_get:
                mock_ops = MagicMock()
                result_obj = MagicMock()
                result_obj.to_dict.return_value = {"status": "ok"}
                mock_ops.write_file.return_value = result_obj
                mock_get.return_value = mock_ops
                result = json.loads(write_file_tool("target.py", "test\n"))
                assert "error" in result
                assert "cross-profile warning" in result["error"]


if __name__ == "__main__":
    pytest.main([__file__, "-v"])