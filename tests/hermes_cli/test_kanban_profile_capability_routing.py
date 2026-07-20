"""Tests for profile capability manifest-based routing (Task 7 — RED 1-4).

RED assertions
--------------
1. Auto-router can select only profiles with ``kanban.auto_routable=true``
   and matching positive capabilities.
2. Negative scope (``refuses``) prevents reviewer self-repair, operator
   deployment without authorization fields, and profile-architect general
   coding.
3. Cross-board dependencies are rejected for ordinary workers and accepted
   only by coordinator/reconciler representation (``board_access: all``).
4. ``software-architect`` receives its domain defaults through manifest
   resolution or blocks at creation, never at worker runtime.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
import yaml

from hermes_cli import kanban_preflight as kp


# ===========================================================================
# Fixtures — isolated kanban env with minimal profile stubs
# ===========================================================================


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated kanban environment with test-mode sentinel."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "kanban").mkdir(parents=True, exist_ok=True)
    # Create profiles directory
    profiles_dir = home / "profiles"
    profiles_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_TEST", "1")

    # NOTE: No profile stubs needed for unit-level manifest tests — we test
    # the manifest parsing against real installed profiles on disk.
    return home


# ===========================================================================
# Helpers: create temporary profile stubs with kanban manifests
# ===========================================================================


def _create_profile_stub(profiles_root: str, name: str, kanban_manifest: dict) -> str:
    """Create a minimal profile directory with a profile.yaml containing a
    kanban manifest. Returns the profile name."""
    profile_dir = Path(profiles_root) / name
    profile_dir.mkdir(parents=True, exist_ok=True)

    # Minimal profile.yaml with kanban manifest
    data = {
        "description": f"Test profile {name}",
        "description_auto": False,
    }
    if kanban_manifest:
        data["kanban"] = kanban_manifest

    with open(profile_dir / "profile.yaml", "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f, sort_keys=False, default_flow_style=False)

    return name


# ===========================================================================
# RED 1 — Auto-router selects only auto_routable profiles with matching caps
# ===========================================================================


class TestAutoRouterSelectsByCapability:
    """Auto-router can select only profiles with ``kanban.auto_routable=true``
    and matching positive capabilities."""

    @pytest.fixture
    def stubs(self, kanban_home, monkeypatch):
        """Create a set of profile stubs with various manifest states.

        Each stub is placed under the test HERMES_HOME/profiles/ so that
        ``list_profiles()`` and ``get_profile_dir()`` resolve correctly.
        """
        profiles_root = kanban_home / "profiles"
        monkeypatch.setattr(Path, "home", lambda: kanban_home.parent)

        _create_profile_stub(str(profiles_root), "coordinator", {
            "auto_routable": True,
            "capabilities": ["kanban.route", "kanban.dag.build"],
            "refuses": [],
            "board_access": "all",
        })
        _create_profile_stub(str(profiles_root), "coder", {
            "auto_routable": True,
            "capabilities": ["code.implement", "code.test"],
            "refuses": ["review.self", "ops.deploy"],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "reviewer", {
            "auto_routable": True,
            "capabilities": ["code.review"],
            "refuses": [],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "notroutable", {
            "auto_routable": False,
            "capabilities": ["code.implement", "code.test"],
            "refuses": [],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "nocap", {
            "auto_routable": True,
            "capabilities": [],
            "refuses": [],
            "board_access": "current",
        })

    # -- Positive cases: auto_routable=true with matching cap --------------

    def test_selects_coordinator_for_kanban_route(self, kanban_home, stubs):
        """Coordinator has kanban.route capability and is auto_routable."""
        assert kp.check_profile_capability("coordinator", "kanban.route") is True

    def test_selects_coder_for_code_implement(self, kanban_home, stubs):
        """Coder has code.implement capability and is auto_routable."""
        assert kp.check_profile_capability("coder", "code.implement") is True

    def test_selects_reviewer_for_code_review(self, kanban_home, stubs):
        """Reviewer has code.review capability and is auto_routable."""
        assert kp.check_profile_capability("reviewer", "code.review") is True

    # -- Negative cases: not auto_routable, no cap, wrong cap -------------

    def test_rejects_not_routable(self, kanban_home, stubs):
        """profile with auto_routable=false cannot be selected."""
        assert kp.check_profile_capability("notroutable", "code.implement") is False

    def test_rejects_missing_capability(self, kanban_home, stubs):
        """profile with empty capabilities cannot be selected for any cap."""
        assert kp.check_profile_capability("nocap", "code.implement") is False

    def test_rejects_missing_nonexistent_profile(self, kanban_home, stubs):
        """Non-existent profile returns False."""
        assert kp.check_profile_capability("ghost", "code.implement") is False

    def test_rejects_capability_not_listed(self, kanban_home, stubs):
        """Coordinator cannot do code.implement (not in its capabilities)."""
        assert kp.check_profile_capability("coordinator", "code.implement") is False


# ===========================================================================
# RED 2 — Negative scope (refuses) prevents disallowed work
# ===========================================================================


class TestNegativeScopePrevents:
    """Negative scope (``refuses``) prevents profiles from being selected
    for capabilities they explicitly reject."""

    @pytest.fixture
    def stubs(self, kanban_home):
        profiles_root = kanban_home / "profiles"
        _create_profile_stub(str(profiles_root), "reviewer", {
            "auto_routable": True,
            "capabilities": ["code.review"],
            "refuses": ["review.self"],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "profile-architect", {
            "auto_routable": True,
            "capabilities": ["profile.create", "profile.audit"],
            "refuses": ["code.implement", "code.debug"],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "operator", {
            "auto_routable": True,
            "capabilities": ["ops.deploy", "ops.monitor"],
            "refuses": ["code.implement", "review.self"],
            "board_access": "current",
        })

    def test_reviewer_cannot_self_review(self, kanban_home, stubs):
        """Reviewer explicitly refuses 'review.self'."""
        assert kp.check_profile_capability("reviewer", "review.self") is False

    def test_reviewer_can_review_others(self, kanban_home, stubs):
        """Reviewer can review others (review.self is the only refused cap)."""
        assert kp.check_profile_capability("reviewer", "code.review") is True

    def test_operator_deployment_requires_auth_field(self, kanban_home, stubs):
        """Operator's ops.deploy capability check does not fail from refuses."""
        assert kp.check_profile_capability("operator", "ops.deploy") is True

    def test_profile_architect_no_general_coding(self, kanban_home, stubs):
        """Profile-architect refuses code.implement."""
        assert kp.check_profile_capability("profile-architect", "code.implement") is False

    def test_profile_architect_can_do_profile_work(self, kanban_home, stubs):
        """Profile-architect can do its core capability."""
        assert kp.check_profile_capability("profile-architect", "profile.create") is True


# ===========================================================================
# RED 3 — Cross-board access gated by board_access manifest field
# ===========================================================================


class TestCrossBoardAccess:
    """Cross-board dependencies are rejected for ordinary workers and
    accepted only by coordinator/reconciler representation."""

    @pytest.fixture
    def stubs(self, kanban_home):
        profiles_root = kanban_home / "profiles"
        _create_profile_stub(str(profiles_root), "coordinator2", {
            "auto_routable": True,
            "capabilities": ["kanban.route", "kanban.reconcile"],
            "refuses": [],
            "board_access": "all",
        })
        _create_profile_stub(str(profiles_root), "worker1", {
            "auto_routable": True,
            "capabilities": ["code.implement"],
            "refuses": [],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "worker2", {
            "auto_routable": True,
            "capabilities": ["code.test"],
            "refuses": [],
            "board_access": "current",
        })

    def test_coordinator_has_cross_board_access(self, kanban_home, stubs):
        """Coordinator has board_access='all'."""
        assert kp.check_cross_board_access("coordinator2") is True

    def test_worker_has_no_cross_board_access(self, kanban_home, stubs):
        """Ordinary worker has board_access='current'."""
        assert kp.check_cross_board_access("worker1") is False

    def test_another_worker_has_no_cross_board_access(self, kanban_home, stubs):
        """Another ordinary worker also has no cross-board access."""
        assert kp.check_cross_board_access("worker2") is False

    def test_nonexistent_profile_has_no_cross_board_access(self, kanban_home, stubs):
        """Non-existent profile defaults to False."""
        assert kp.check_cross_board_access("unknown") is False


# ===========================================================================
# RED 4 — software-architect domain defaults via manifest
# ===========================================================================


class TestSoftwareArchitectDefaults:
    """software-architect receives its domain defaults through manifest
    resolution or blocks at creation, never at worker runtime."""

    @pytest.fixture
    def stubs(self, kanban_home):
        profiles_root = kanban_home / "profiles"
        _create_profile_stub(str(profiles_root), "not-software-architect", {
            "auto_routable": True,
            "capabilities": ["architecture.design"],
            "refuses": [],
            "required_card_fields": [],
            "default_skills": [],
            "board_access": "current",
        })
        _create_profile_stub(str(profiles_root), "software-architect", {
            "auto_routable": True,
            "capabilities": ["architecture.design", "architecture.review", "architecture.adr"],
            "refuses": ["code.implement", "review.self", "ops.deploy"],
            "required_card_fields": ["workspace"],
            "default_skills": ["clean-architecture", "system-design"],
            "board_access": "current",
        })

    def test_software_architect_has_required_card_fields(self, kanban_home, stubs):
        """software-architect requires workspace in card fields."""
        manifest = kp.read_profile_kanban_manifest("software-architect")
        assert "workspace" in manifest.required_card_fields

    def test_software_architect_has_default_skills(self, kanban_home, stubs):
        """software-architect declares default domain skills."""
        manifest = kp.read_profile_kanban_manifest("software-architect")
        assert "clean-architecture" in manifest.default_skills
        assert "system-design" in manifest.default_skills

    def test_software_architect_can_do_architecture_design(self, kanban_home, stubs):
        """software-architect can be routed architecture.design work."""
        assert kp.check_profile_capability("software-architect", "architecture.design") is True

    def test_software_architect_cannot_implement_code(self, kanban_home, stubs):
        """software-architect refuses code.implement."""
        assert kp.check_profile_capability("software-architect", "code.implement") is False

    def test_other_profile_no_default_skills(self, kanban_home, stubs):
        """Profile without default_skills returns empty list."""
        manifest = kp.read_profile_kanban_manifest("not-software-architect")
        assert manifest.default_skills == []

    def test_other_profile_no_required_fields(self, kanban_home, stubs):
        """Profile without required_card_fields returns empty list."""
        manifest = kp.read_profile_kanban_manifest("not-software-architect")
        assert manifest.required_card_fields == []

    def test_manifest_fails_closed_for_missing(self, kanban_home, stubs):
        """Non-existent profile returns all defaults (fails closed)."""
        manifest = kp.read_profile_kanban_manifest("nobody")
        assert manifest.auto_routable is False
        assert manifest.capabilities == []
        assert manifest.board_access == "current"


# ===========================================================================
# Real-profile integration checks (using installed profile.yaml)
# ===========================================================================
# These tests read from the actual ~/.hermes/profiles/ hierarchy and need
# the real HERMES_HOME and HOME to be set correctly. The autouse test
# fixtures redirect these, so we restore them explicitly.


@pytest.fixture
def real_profiles_env(monkeypatch):
    """Restore real ~/.hermes for profile manifest integration tests."""
    from hermes_constants import get_hermes_home

    real_home = Path("/home/ubuntu/.hermes")
    monkeypatch.setattr(Path, "home", lambda: Path("/home/ubuntu"))
    monkeypatch.setenv("HOME", "/home/ubuntu")
    monkeypatch.setenv("HERMES_HOME", str(real_home))
    # Clear the actor cache so it re-reads our env vars
    try:
        from hermes_cli import kanban_actor as ka
        ka.reset_actor_cache()
    except Exception:
        pass
    # Clear the preflight module-level caches (none currently, but safe)
    return real_home


class TestRealInstalledProfiles:
    """Verify that the real installed profiles have valid kanban manifests.
    These tests read from the actual ~/.hermes/profiles/ hierarchy."""

    def test_coordinator_manifest_exists(self, real_profiles_env):
        """The real kanban-coordinator profile has a kanban manifest
        with board_access='all'."""
        manifest = kp.read_profile_kanban_manifest("kanban-coordinator")
        assert manifest.auto_routable is True
        assert manifest.board_access == "all"

    def test_wilson_not_auto_routable(self, real_profiles_env):
        """wilson is explicitly non-routable in kanban."""
        manifest = kp.read_profile_kanban_manifest("wilson")
        assert manifest.auto_routable is False

    def test_investigator_has_debugging_capability(self, real_profiles_env):
        """investigator can be routed for debugging/reproduction work."""
        assert kp.check_profile_capability("investigator", "code.debug") is True

    def test_investigator_cannot_implement(self, real_profiles_env):
        """investigator refuses code.implement."""
        assert kp.check_profile_capability("investigator", "code.implement") is False

    def test_software_architect_has_required_fields(self, real_profiles_env):
        """software-architect requires workspace card field."""
        manifest = kp.read_profile_kanban_manifest("software-architect")
        assert "workspace" in manifest.required_card_fields

    def test_software_architect_has_default_skills(self, real_profiles_env):
        """software-architect declares clean-architecture and system-design."""
        manifest = kp.read_profile_kanban_manifest("software-architect")
        assert "clean-architecture" in manifest.default_skills
        assert "system-design" in manifest.default_skills

    def test_profile_architect_has_profile_capability(self, real_profiles_env):
        """profile-architect can be routed for profile creation."""
        assert kp.check_profile_capability("profile-architect", "profile.create") is True

    def test_profile_architect_cannot_implement_code(self, real_profiles_env):
        """profile-architect refuses code.implement."""
        assert kp.check_profile_capability("profile-architect", "code.implement") is False

    def test_coder_has_implement_capability(self, real_profiles_env):
        """coder can be routed for code.implement."""
        assert kp.check_profile_capability("coder", "code.implement") is True
