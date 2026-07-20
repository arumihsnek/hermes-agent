"""Tests for kanban test isolation (Task 6 — RED 4-5).

Ensures test/subprocess code cannot accidentally pollute a live board
when importing/using kanban_db.

RED assertions
--------------
4. A subprocess importing ``kanban_db`` before test env setup refuses
   to mutate a non-temporary board (fail-closed when
   ``HERMES_KANBAN_TEST`` is active and DB path is outside
   ``HERMES_HOME``).
5. Every Kanban test resolves the DB inside its isolated temp home
   before first import/mutation (fixtures provide isolation).
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import kanban_actor as ka
from hermes_cli import kanban_db as kb


@pytest.fixture(autouse=True)
def _reset_isolation():
    """Reset actor cache and isolation guard before each test."""
    ka.reset_actor_cache()
    ka.reset_isolation_guard()
    yield
    ka.reset_isolation_guard()
    ka.reset_actor_cache()


class TestGuardBoardIsolation:
    """When HERMES_KANBAN_TEST is set, the board DB must be inside
    HERMES_HOME. Otherwise mutations are refused."""

    def test_refuses_mutation_when_db_is_outside_home(self, tmp_path, monkeypatch):
        """Test-mode with a DB path outside HERMES_HOME refuses mutation."""
        # HERMES_HOME points to one tempdir ...
        home = tmp_path / ".hermes"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_KANBAN_TEST", "1")

        # ... but kanban_db_path() resolves to a completely different location
        # (outside hermes_home) via the canonical resolution chain.
        # We need to force the kanban DB to resolve somewhere outside home.
        # The simplest way: set HERMES_KANBAN_DB to a path outside home.
        outside_db = tmp_path / "outside" / "kanban.db"
        outside_db.parent.mkdir()
        monkeypatch.setenv("HERMES_KANBAN_DB", str(outside_db))
        ka.reset_actor_cache()

        with pytest.raises(ka.BoardIsolationError):
            ka.guard_board_isolation()

    def test_allows_mutation_when_db_is_inside_home(self, tmp_path, monkeypatch):
        """When HERMES_HOME contains the kanban DB, mutation is allowed."""
        home = tmp_path / ".hermes"
        home.mkdir()
        (home / "kanban").mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setenv("HERMES_KANBAN_TEST", "1")
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        kb.init_db()
        ka.reset_actor_cache()

        # Should not raise
        ka.guard_board_isolation()

    def test_allows_mutation_when_no_test_sentinel(self, tmp_path, monkeypatch):
        """Without HERMES_KANBAN_TEST, no isolation enforcement."""
        home = tmp_path / ".hermes"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.delenv("HERMES_KANBAN_TEST", raising=False)
        ka.reset_actor_cache()

        # Should not raise regardless of DB location
        ka.guard_board_isolation()

    def test_fails_when_home_not_set_in_test_mode(self, monkeypatch):
        """HERMES_KANBAN_TEST=1 without HERMES_HOME raises."""
        monkeypatch.setenv("HERMES_KANBAN_TEST", "1")
        monkeypatch.delenv("HERMES_HOME", raising=False)
        ka.reset_actor_cache()

        with pytest.raises(ka.BoardIsolationError):
            ka.guard_board_isolation()


# ===========================================================================
# RED 5 — Kanban test fixtures resolve DB inside isolated temp home
# ===========================================================================


class TestKanbanTestFixtureIsolation:
    """Every kanban test must resolve its DB path inside the isolated
    test HERMES_HOME before first mutation."""

    def test_kanban_home_contains_the_board_db(self, tmp_path, monkeypatch):
        """Verify that after setting up the test fixture, the kanban DB
        resolves to a path inside HERMES_HOME."""
        home = tmp_path / ".hermes"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        kb.init_db()

        db_path = str(Path(kb.kanban_db_path()).resolve())
        hermes_home = str(Path(home).resolve())

        assert db_path.startswith(hermes_home), (
            f"kanban DB at {db_path} is not inside HERMES_HOME {hermes_home}"
        )

    def test_mutation_inside_isolated_home_succeeds(self, tmp_path, monkeypatch):
        """A task can be created and archived when DB is inside HERMES_HOME
        and test mode sentinel is active."""
        home = tmp_path / ".hermes"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("HERMES_KANBAN_TEST", "1")
        monkeypatch.setenv("HERMES_PROFILE", "test")
        kb.init_db()

        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="isolation-test", assignee="test")
            assert tid is not None

            task = kb.get_task(conn, tid)
            assert task is not None
            assert task.title == "isolation-test"
        finally:
            conn.close()

    def test_multiple_tests_use_different_homes(self, tmp_path, monkeypatch):
        """Two sequential fixtures must use different isolation homes.
        This is enforced by pytest's tmp_path being per-function."""
        # First home
        home1 = tmp_path / ".hermes"
        home1.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home1))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        kb.init_db()

        conn1 = kb.connect()
        try:
            tid_1 = kb.create_task(conn1, title="first", assignee="tester")
            assert tid_1 is not None
            first_db_path = str(Path(kb.kanban_db_path()).resolve())
        finally:
            conn1.close()

        # Second home (simulating a different test)
        home2 = tmp_path / ".hermes2"
        home2.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("HERMES_HOME", str(home2))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        kb.init_db()

        conn2 = kb.connect()
        try:
            tid_2 = kb.create_task(conn2, title="second", assignee="tester")
            assert tid_2 is not None
            second_db_path = str(Path(kb.kanban_db_path()).resolve())
        finally:
            conn2.close()

        # They must be different DBs
        assert first_db_path != second_db_path, "two homes must produce different DB paths"
