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


# ---------------------------------------------------------------------------
# Profile capability manifest helpers (Task 7)
# ---------------------------------------------------------------------------

# Schema for the optional ``kanban:`` section in profile.yaml
#
# kanban:
#   auto_routable: true|false        # whether the dispatcher auto-routes here
#   capabilities:                    # positive capability claims
#     - category.action
#   refuses:                         # negative capability claims
#     - category.action
#   required_card_fields: []         # fields the card must have (workspace, etc.)
#   default_skills: []               # skills to load unless overridden
#   board_access: current|all        # 'current' (default) or 'all' (coordinator)

KANBAN_MANIFEST_DEFAULTS = {
    "auto_routable": False,
    "capabilities": [],
    "refuses": [],
    "required_card_fields": [],
    "default_skills": [],
    "board_access": "current",
}


@dataclass
class KanbanProfileManifest:
    """Parsed kanban capability manifest for a profile."""

    auto_routable: bool = False
    capabilities: list[str] = field(default_factory=list)
    refuses: list[str] = field(default_factory=list)
    required_card_fields: list[str] = field(default_factory=list)
    default_skills: list[str] = field(default_factory=list)
    board_access: str = "current"


def read_profile_kanban_manifest(profile_name: str) -> KanbanProfileManifest:
    """Read the ``kanban:`` section from a profile's profile.yaml.

    Returns a ``KanbanProfileManifest`` with defaults filled in when
    the section is missing or the profile doesn't exist.
    Never raises — a corrupt or missing profile.yaml returns defaults.
    """
    from hermes_cli import profiles as profiles_mod

    try:
        profile_dir = profiles_mod.get_profile_dir(profile_name)
    except Exception:
        return KanbanProfileManifest()

    profile_yaml_path = profile_dir / "profile.yaml"
    if not profile_yaml_path.is_file():
        return KanbanProfileManifest()

    try:
        import yaml
        with open(profile_yaml_path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception:
        return KanbanProfileManifest()

    kanban_raw = data.get("kanban", {}) or {}
    if not isinstance(kanban_raw, dict):
        return KanbanProfileManifest()

    return KanbanProfileManifest(
        auto_routable=bool(kanban_raw.get("auto_routable", False)),
        capabilities=list(kanban_raw.get("capabilities", []) or []),
        refuses=list(kanban_raw.get("refuses", []) or []),
        required_card_fields=list(kanban_raw.get("required_card_fields", []) or []),
        default_skills=list(kanban_raw.get("default_skills", []) or []),
        board_access=str(kanban_raw.get("board_access", "current")),
    )


def check_profile_capability(
    profile_name: str,
    required_capability: str,
) -> bool:
    """Check whether a profile can handle a required capability.

    A profile is considered capable when:
    1. It exists and has ``auto_routable=true``.
    2. The required capability is listed in ``capabilities``.
    3. The required capability is NOT listed in ``refuses``.

    An empty capabilities list means the profile has no advertised
    capabilities — no work is routable to it via the auto-router.

    Returns False when the profile doesn't exist, is not auto-routable,
    doesn't list the capability, or explicitly refuses it.
    """
    manifest = read_profile_kanban_manifest(profile_name)
    if not manifest.auto_routable:
        return False
    if required_capability in manifest.refuses:
        return False
    # Empty capabilities means the profile cannot be auto-routed
    if not manifest.capabilities:
        return False
    if required_capability not in manifest.capabilities:
        return False
    return True


def check_cross_board_access(profile_name: str) -> bool:
    """Check whether a profile has cross-board (``all``) access.

    Only the coordinator/reconciler profile should have ``board_access: all``.
    Ordinary workers default to ``board_access: current``.
    """
    manifest = read_profile_kanban_manifest(profile_name)
    return manifest.board_access == "all"


def get_routable_profiles(required_capability: str) -> list[str]:
    """Return all profiles that could handle a given capability.

    Scans installed profiles and returns names where
    ``check_profile_capability()`` returns True.
    """
    from hermes_cli import profiles as profiles_mod

    routable: list[str] = []
    try:
        for info in profiles_mod.list_profiles():
            if info.name and check_profile_capability(info.name, required_capability):
                routable.append(info.name)
    except Exception:
        pass
    return routable


def creation_preflight(
    *,
    workspace_kind: str = "scratch",
    workspace_path: Optional[str] = None,
    assignee: Optional[str] = None,
    skills: Optional[list[str]] = None,
    task_id: Optional[str] = None,
) -> PreflightResult:
    """Run all creation-time preflight checks.

    Validates workspace, assignee/profile, required skills, and profile
    capability manifest. When task_id is provided, also checks whether
    the task exists in the DB.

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

    # Also validate profile capability manifest when an assignee is provided.
    if assignee:
        pm_result = validate_profile_manifest_preflight(assignee)
        all_errors.extend(pm_result.errors)
        all_warnings.extend(pm_result.warnings)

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


def validate_profile_manifest_preflight(profile_name: str) -> PreflightResult:
    """Validate a profile's kanban capability manifest.

    Checks:
    1. The profile must be auto_routable (capable of being auto-routed).
    2. The profile must have at least one capability advertised.

    This ensures that auto-routing never assigns work to profiles that
    haven't explicitly opted in with a valid capability manifest.
    """
    errors: list[str] = []
    manifest = read_profile_kanban_manifest(profile_name)
    if not manifest.auto_routable:
        errors.append(
            f"profile {profile_name!r} is not auto_routable; "
            f"set kanban.auto_routable=true in profile.yaml to enable routing"
        )
    if not manifest.capabilities:
        errors.append(
            f"profile {profile_name!r} has no advertised capabilities; "
            f"set kanban.capabilities in profile.yaml"
        )
    return PreflightResult(ok=len(errors) == 0, errors=errors)
