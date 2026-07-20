"""RED tests for atomic creation preflight (Task 4).

Tests that the preflight service rejects invalid workspaces, missing
profiles, and missing skills BEFORE any rows are committed to the DB.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_preflight as pf
from hermes_cli.kanban_preflight import PreflightResult, creation_preflight


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _make_profile_skills_dir(profile_name: str, skill_names: list[str]) -> None:
    """Create a fake profile with skills for preflight testing."""
    from hermes_cli import profiles
    profile_dir = profiles.get_profile_dir(profile_name)
    skills_dir = profile_dir / "skills"
    for skill in skill_names:
        skill_dir = skills_dir / skill
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(f"# {skill}\n")


# ===== RED 1: Dashboard/API rejects worktree @ relative path (e.g. "dwDf") =====

def test_preflight_rejects_relative_worktree_path():
    """worktree workspace with a relative path must fail preflight."""
    result = creation_preflight(
        workspace_kind="worktree",
        workspace_path="dwDf",
        assignee=None,
        skills=None,
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("relative" in e for e in errors_lower), (
        f"Expected error about relative path, got: {result.errors}"
    )


def test_preflight_rejects_relative_dir_path():
    """dir workspace with a relative path must fail preflight."""
    result = creation_preflight(
        workspace_kind="dir",
        workspace_path="relative/path",
        assignee=None,
        skills=None,
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("relative" in e for e in errors_lower), (
        f"Expected error about relative path, got: {result.errors}"
    )


def test_preflight_accepts_absolute_worktree_path(tmp_path):
    """worktree workspace with an absolute (existing git repo) path must pass."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert creation_preflight(
        workspace_kind="worktree",
        workspace_path=str(repo),
        assignee=None,
        skills=None,
    ).ok


def test_preflight_accepts_scratch_without_path():
    """scratch workspace needs no path — always valid."""
    assert creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee=None,
        skills=None,
    ).ok


# ===== RED 2: Unknown profile / missing skills reject =====

def test_preflight_rejects_nonexistent_profile(monkeypatch):
    """A profile that does not exist must fail preflight."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: False)

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="nonexistent_profile",
        skills=None,
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("profile" in e and "exist" in e for e in errors_lower), (
        f"Expected error about non-existent profile, got: {result.errors}"
    )


def test_preflight_rejects_missing_required_skill(monkeypatch):
    """A task requesting a skill the profile lacks must fail preflight.

    We mock profile_exists to bypass path-resolution issues with temp
    profiles, and use the real skill scanner against a created profile
    dir with an empty skills directory.
    """
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)

    # Override _list_profile_skill_names to return empty set (no skills).
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: set(),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="coder",
        skills=["test-driven-development"],
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("skill" in e for e in errors_lower), (
        f"Expected error about missing skill, got: {result.errors}"
    )


def test_preflight_passes_when_profile_has_required_skills(monkeypatch):
    """Profile with matching installed skills passes preflight."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)

    # Override skill scanner to return the required skills.
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: {"test-driven-development", "systematic-debugging"},
    )
    # Also provide a valid capability manifest.
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=True, capabilities=["code.implement", "code.test"],
        ),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="coder",
        skills=["test-driven-development", "systematic-debugging"],
    )
    assert result.ok, f"Expected preflight to pass, got errors: {result.errors}"


def test_preflight_checks_all_skill_sources(monkeypatch):
    """Skill resolver must find skills across source locations."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: {"local-skill", "bundled-skill"},
    )
    # Also provide a valid capability manifest.
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=True, capabilities=["code.implement", "code.test"],
        ),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        assignee="coder",
        skills=["local-skill", "bundled-skill"],
    )
    assert result.ok, f"Expected pass, got: {result.errors}"


# ===== RED 5: preflight --task unknown exits non-zero with structured output =====

def test_preflight_cli_unknown_task_is_nonzero(kanban_home):
    """Preflight for a non-existent task should return non-zero and
    structured error, never []/exit 0."""
    result = creation_preflight(
        task_id="t_nonexistent_12345",
        workspace_kind="scratch",
        workspace_path=None,
        assignee=None,
        skills=None,
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("not found" in e or "unknown" in e for e in errors_lower), (
        f"Expected 'not found' error, got: {result.errors}"
    )


# ===== RED 6: Decomposition with one invalid child rolls back =====

def test_decompose_invalid_child_rolls_back_graph(kanban_home, monkeypatch):
    """When one child in a decomposition has an invalid path, the entire
    child graph must be rolled back (zero child rows created)."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)

    with kb.connect() as conn:
        root_id = kb.create_task(
            conn, title="parent task", assignee="orchestrator", triage=True,
        )

    children = [
        {
            "title": "valid-child",
            "assignee": "coder",
            "body": "this one is fine",
            "parents": [],
        },
        {
            "title": "invalid-child",
            "assignee": "coder",
            "body": "bad workspace",
            "parents": [],
            "workspace_kind": "worktree",
            "workspace_path": "dwDf",  # relative — rejected
        },
    ]

    with kb.connect_closing() as conn:
        with pytest.raises((ValueError, Exception)) as excinfo:
            kb.decompose_triage_task(
                conn, root_id,
                root_assignee="orchestrator",
                children=children,
                author="test",
            )
        error_msg = str(excinfo.value).lower()
        assert "relative" in error_msg or "dwdf" in error_msg, (
            f"Expected error about relative workspace path, got: {excinfo.value}"
        )

    # Verify no child rows were created.
    with kb.connect_closing() as conn:
        all_tasks = conn.execute(
            "SELECT id FROM tasks WHERE id != ?", (root_id,)
        ).fetchall()
    assert len(all_tasks) == 0, (
        f"Expected zero child tasks after rollback, found: {[r['id'] for r in all_tasks]}"
    )


# ===== Integration: dashboard POST /tasks rejects bad workspace =====

def test_dashboard_preflight_rejects_relative_worktree(kanban_home, tmp_path, monkeypatch):
    """Dashboard POST /tasks with relative worktree path returns 400."""
    import importlib.util as _iu
    import sys as _sys
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)

    repo_root = Path(__file__).resolve().parents[2]
    plugin_file = repo_root / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = _iu.spec_from_file_location(
        "hermes_dashboard_plugin_test_preflight", plugin_file,
    )
    assert spec is not None and spec.loader is not None
    mod = _iu.module_from_spec(spec)
    _sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/kanban")

    client = TestClient(app)
    r = client.post(
        "/api/plugins/kanban/tasks",
        json={
            "title": "test bad workspace",
            "workspace_kind": "worktree",
            "workspace_path": "dwDf",
        },
    )
    assert r.status_code == 400, (
        f"Expected 400 for bad workspace, got {r.status_code}: {r.text}"
    )

    r2 = client.get("/api/plugins/kanban/board")
    assert r2.status_code == 200
    board = r2.json()
    total = sum(len(col["tasks"]) for col in board["columns"])
    assert total == 0, (
        f"Expected zero tasks after failed creation, got {total}"
    )


# ===== RED 6: Profile's default skills satisfy startup contract =====

def test_preflight_profile_default_skills_ok_without_card_forcing(monkeypatch):
    """A profile with its own installed skills must pass preflight even
    when the task does not explicitly force those skills.  This proves
    the "redundant card forcing" scenario: the profile's declared /
    installed skills satisfy its startup contract without the card
    having to list them."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: {
            "test-driven-development",
            "systematic-debugging",
            "clean-architecture",
        },
    )
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=True, capabilities=["architecture.design", "architecture.review"],
        ),
    )

    # No explicit skills passed — the profile's own skills should suffice.
    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="software-architect",
        skills=None,
    )
    assert result.ok, (
        f"Profile with installed skills should pass preflight without "
        f"redundant card forcing, got errors: {result.errors}"
    )


def test_preflight_profile_default_skills_ok_with_empty_list(monkeypatch):
    """Explicitly empty skills list should still pass — the profile's
    own skills are what matter, not a redundant empty card list."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: {"test-driven-development"},
    )
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=True, capabilities=["code.implement"],
        ),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="coder",
        skills=[],
    )
    assert result.ok, (
        f"Empty skills list should pass (profile has its own skills), "
        f"got errors: {result.errors}"
    )


# ===== Finding 1: Validate profile capability manifest in preflight =====

def test_creation_preflight_rejects_profile_without_auto_routable(monkeypatch):
    """A profile that is not auto_routable must fail creation_preflight
    when an assignee is provided."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: set(),
    )
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=False, capabilities=["code.implement"],
        ),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="not-auto-routable",
        skills=None,
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("auto_routable" in e or "not routable" in e for e in errors_lower), (
        f"Expected error about auto_routable, got: {result.errors}"
    )


def test_creation_preflight_rejects_profile_without_capabilities(monkeypatch):
    """A profile that is auto_routable but has no capabilities must fail."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: set(),
    )
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=True, capabilities=[],
        ),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="no-capabilities",
        skills=None,
    )
    assert not result.ok
    errors_lower = [e.lower() for e in result.errors]
    assert any("capabilities" in e and ("none" in e or "empty" in e or "no" in e)
               for e in errors_lower), (
        f"Expected error about empty capabilities, got: {result.errors}"
    )


def test_creation_preflight_passes_with_valid_manifest(monkeypatch):
    """A profile that is auto_routable with capabilities must pass."""
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name, **kw: True)
    monkeypatch.setattr(
        pf, "_list_profile_skill_names",
        lambda profile_name: set(),
    )
    monkeypatch.setattr(
        pf, "read_profile_kanban_manifest",
        lambda profile_name: pf.KanbanProfileManifest(
            auto_routable=True, capabilities=["code.implement", "code.test"],
        ),
    )

    result = creation_preflight(
        workspace_kind="scratch",
        workspace_path=None,
        assignee="coder",
        skills=None,
    )
    assert result.ok, f"Expected pass, got: {result.errors}"
