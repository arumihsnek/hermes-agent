"""Pure preflight validation service for Kanban task creation.

Centralises workspace, profile, and skill validation used by CLI, dashboard,
decomposer, and dispatcher. Preflight runs BEFORE any DB rows are committed.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class PreflightResult:
    """Result of a preflight check."""
    ok: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _list_profile_skill_names(profile_name: str) -> set[str]:
    """Return the set of installed skill names for a profile.

    Scans the profile's skills directory for SKILL.md files.
    Returns an empty set if the profile doesn't exist or has no skills.
    """
    from hermes_cli import profiles as profiles_mod
    try:
        profile_dir = profiles_mod.get_profile_dir(profile_name)
    except Exception:
        return set()

    skills_dir = profile_dir / "skills"
    if not skills_dir.is_dir():
        return set()

    from agent.skill_utils import is_excluded_skill_path

    names: set[str] = set()
    try:
        for md in skills_dir.rglob("SKILL.md"):
            if is_excluded_skill_path(md):
                continue
            # The skill name is the parent directory name.
            name = md.parent.name
            if name:
                names.add(name)
    except Exception:
        pass
    return names


# ---------------------------------------------------------------------------
# Public preflight checkers
# ---------------------------------------------------------------------------

def validate_workspace_preflight(
    workspace_kind: str,
    workspace_path: Optional[str],
) -> PreflightResult:
    """Validate workspace parameters at creation time.

    - scratch: always valid (no path needed)
    - dir: path must be absolute if provided (resolved later from board
      defaults or materialized at claim time)
    - worktree: path must be absolute if provided (resolved/created at
      claim time via resolve_workspace); the path is not required to
      exist yet since it may be a linked worktree to be materialized.
    """
    errors: list[str] = []
    kind = workspace_kind or "scratch"

    if kind == "scratch":
        return PreflightResult(ok=True)

    if kind in ("dir", "worktree"):
        if not workspace_path:
            # Path may be resolved from board defaults later; don't
            # reject here — create_task handles this by either
            # resolving default_workdir or raising a clear error.
            return PreflightResult(ok=True)

        p = Path(workspace_path)
        if not p.is_absolute():
            errors.append(
                f"workspace_path {workspace_path!r} is not an absolute path; "
                f"use an absolute path (relative paths are ambiguous)"
            )
            return PreflightResult(ok=False, errors=errors)

        # For worktree: the path does not need to exist yet. The
        # resolve_workspace() call at claim time handles materialization
        # (creating the linked worktree or checking the existing path).
        # For dir: the path does not need to exist yet either — it's
        # created at resolve time.
        # All we check here is that the path is absolute (no relative
        # paths that could be confused-deputy traversal vectors).

    return PreflightResult(ok=len(errors) == 0, errors=errors)


def validate_profile_skills_preflight(
    assignee: Optional[str],
    skills: Optional[list[str]],
) -> PreflightResult:
    """Check that the profile exists and has the requested skills."""
    errors: list[str] = []

    if not assignee:
        return PreflightResult(ok=True)

    from hermes_cli import profiles as profiles_mod

    try:
        exists = profiles_mod.profile_exists(assignee)
    except Exception:
        exists = False

    if not exists:
        errors.append(
            f"profile {assignee!r} does not exist"
        )
        return PreflightResult(ok=False, errors=errors)

    requested = list(skills) if skills else []
    if not requested:
        return PreflightResult(ok=True)

    installed_names = _list_profile_skill_names(assignee)
    missing = [s for s in requested if s not in installed_names]
    if missing:
        errors.append(
            f"profile {assignee!r} is missing requested skill(s): "
            f"{', '.join(missing)}"
        )

    return PreflightResult(ok=len(errors) == 0, errors=errors)


def creation_preflight(
    *,
    workspace_kind: str = "scratch",
    workspace_path: Optional[str] = None,
    assignee: Optional[str] = None,
    skills: Optional[list[str]] = None,
    task_id: Optional[str] = None,
) -> PreflightResult:
    """Run all creation-time preflight checks.

    Validates workspace, assignee/profile, and required skills.
    When task_id is provided, also checks whether the task exists
    in the DB.

    Returns a PreflightResult with all errors collected.
    """
    all_errors: list[str] = []
    all_warnings: list[str] = []

    ws_result = validate_workspace_preflight(workspace_kind, workspace_path)
    all_errors.extend(ws_result.errors)
    all_warnings.extend(ws_result.warnings)

    ps_result = validate_profile_skills_preflight(assignee, skills)
    all_errors.extend(ps_result.errors)
    all_warnings.extend(ps_result.warnings)

    if task_id:
        from hermes_cli import kanban_db as kb
        try:
            with kb.connect_closing() as conn:
                task = kb.get_task(conn, task_id)
        except Exception:
            task = None
        if task is None:
            all_errors.append(
                f"task {task_id!r} not found"
            )

    return PreflightResult(
        ok=len(all_errors) == 0,
        errors=all_errors,
        warnings=all_warnings,
    )
