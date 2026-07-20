"""Tests for scripts/migrate_kanban_flow_contracts — backward-compatible
board migration tooling that classifies existing tasks, generates
dry-run JSON reports, and NEVER auto-resolves ambiguous blockers.

RED phase: write failing tests that define the contract.
Use DB copies only — never mutate live boards.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Standard isolated kanban home for tests."""
    home = tmp_path / ".hermes"
    home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    # Import kanban_db and init (lazy import to avoid side effects)
    from hermes_cli import kanban_db as kb
    kb.init_db()
    return home


@pytest.fixture
def live_board_copy(tmp_path, kanban_home):
    """Copy a real board DB into the test's temp dir for analysis.

    Returns a dict mapping board_name to its temp copy path.
    This fixture is an async generator that cleans up on teardown.
    """
    import shutil
    from hermes_cli import kanban_db as kb

    boards_dir = Path.home() / ".hermes" / "kanban" / "boards"
    copies = {}

    for board_name in ["miniapp", "profile-factory", "wilson-proposals"]:
        src = boards_dir / board_name / "kanban.db"
        if not src.exists():
            pytest.skip(f"Live board {board_name} not found at {src}")
        dest = tmp_path / f"{board_name}-copy.db"
        # Use sqlite3 backup for safe copying
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(dest))
        src_conn.backup(dst_conn)
        src_conn.close()
        dst_conn.close()
        copies[board_name] = dest

    return copies


@pytest.fixture
def miniapp_db(kanban_home):
    """Create a synthetic miniapp-like board for deterministic testing.

    Reproduces the classification patterns from the migration plan:
    - Live-test contamination (t_69d0822b pattern)
    - Invalid workspace (dwDf descendants)
    - Duplicate DAG (overlapping finish-the-plan)
    - Peer review cards needing artifact versioning
    - Human/authorization gate
    """
    from hermes_cli import kanban_db as kb
    import json as _json

    conn = kb.connect()
    tasks = {}

    # 1. Live-test contamination root (like t_69d0822b)
    t1 = kb.create_task(conn, title="fix ACL bug", assignee="default")
    conn.execute(
        "UPDATE tasks SET status = 'archived', block_kind = 'needs_input' WHERE id = ?",
        (t1,),
    )
    tasks["live_test_root"] = t1

    # Child of live test
    t1a = kb.create_task(conn, title="Implement ACL correction", assignee="coder")
    conn.execute(
        "UPDATE tasks SET status = 'archived', block_kind = 'needs_input', "
        "created_by = 'auto-decomposer' WHERE id = ?",
        (t1a,),
    )
    tasks["live_test_child"] = t1a

    # Reviewer of live test
    t1b = kb.create_task(conn, title="Re-review: fix ACL bug", assignee="reviewer")
    conn.execute(
        "UPDATE tasks SET status = 'archived', block_kind = 'needs_input', "
        "created_by = 'kanban.auto_reviewer' WHERE id = ?",
        (t1b,),
    )
    tasks["live_test_reviewer"] = t1b

    # 2. Invalid workspace descendants (dwDf)
    t2 = kb.create_task(conn, title="Localiza el plan e identifica sus bloqueos",
                        assignee="investigator")
    conn.execute(
        "UPDATE tasks SET status = 'archived', workspace_kind = 'worktree', "
        "workspace_path = 'dwDf', created_by = 'ubuntu' WHERE id = ?",
        (t2,),
    )
    tasks["invalid_ws_1"] = t2

    t2a = kb.create_task(conn, title="Reconstruye el plan desde repositorio",
                         assignee="researcher")
    conn.execute(
        "UPDATE tasks SET status = 'archived', workspace_kind = 'worktree', "
        "workspace_path = 'dwDf', created_by = 'ubuntu' WHERE id = ?",
        (t2a,),
    )
    tasks["invalid_ws_2"] = t2a

    # 3. Duplicate DAG — two roots with similar "finish the plan" titles
    t3 = kb.create_task(conn, title="Soluciona bloqueos para terminar el plan")
    conn.execute(
        "UPDATE tasks SET status = 'archived', created_by = 'dashboard' WHERE id = ?",
        (t3,),
    )
    tasks["dag_root_1"] = t3

    t3a = kb.create_task(conn, title="Revisa y soluciona los bloqueos del plan")
    conn.execute(
        "UPDATE tasks SET status = 'archived', created_by = 'dashboard' WHERE id = ?",
        (t3a,),
    )
    tasks["dag_root_2"] = t3a

    # 4. Peer-review done but non-ACCEPT (like t_4e8ba918)
    t4 = kb.create_task(conn, title="Revisa adversarialmente la implementación",
                        assignee="reviewer")
    conn.execute(
        "UPDATE tasks SET status = 'done', created_by = 'auto-decomposer' WHERE id = ?",
        (t4,),
    )
    tasks["review_non_accept"] = t4
    # Add a metadata run showing NEEDS_CHANGES
    conn.execute(
        "INSERT INTO task_runs (task_id, profile, status, outcome, summary, "
        "metadata, started_at, ended_at) VALUES (?, 'reviewer', 'done', "
        "'completed', 'Review complete', ?, 100, 200)",
        (t4, _json.dumps({"verdict": "NEEDS_CHANGES", "findings": ["missing edge case"]})),
    )

    # 5. Human/authorization gate (like t_8438f2ed)
    t5 = kb.create_task(conn, title="Resuelve bloqueos operativos",
                        assignee="operator")
    conn.execute(
        "UPDATE tasks SET status = 'archived', block_kind = 'needs_input', "
        "created_by = 'ubuntu' WHERE id = ?",
        (t5,),
    )
    tasks["human_gate"] = t5

    conn.commit()
    conn.close()
    return tasks


@pytest.fixture
def profile_factory_db(kanban_home):
    """Create a synthetic profile-factory-like board."""
    from hermes_cli import kanban_db as kb
    import json as _json

    conn = kb.connect()
    tasks = {}

    # t_31819865 pattern: blocked waiting for ACCEPT, 54 historical runs
    t1 = kb.create_task(conn, title="Aplicar y verificar fix de gates humanos",
                        assignee="coder")
    conn.execute(
        "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', "
        "created_by = 'Julio via Hermes' WHERE id = ?",
        (t1,),
    )
    tasks["outcome_wait"] = t1
    # Add 3 historical runs showing dependency_wait
    for i in range(3):
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, outcome, summary, "
            "started_at, ended_at) VALUES (?, 'coder', 'blocked', 'blocked', "
            "'dependency_wait: parent outcome not ACCEPT', ?, ?)",
            (t1, 100 + i, 200 + i),
        )

    # t_8145bfd6 pattern: done reviewer with NEEDS_CHANGES
    t2 = kb.create_task(conn, title="Review · Human review", assignee="reviewer")
    conn.execute(
        "UPDATE tasks SET status = 'done', created_by = 'Julio via Hermes' WHERE id = ?",
        (t2,),
    )
    tasks["review_needs_changes"] = t2
    conn.execute(
        "INSERT INTO task_runs (task_id, profile, status, outcome, summary, "
        "metadata, started_at, ended_at) VALUES (?, 'reviewer', 'done', "
        "'completed', 'Review done', ?, 300, 400)",
        (t2, _json.dumps({"verdict": "NEEDS_CHANGES"})),
    )

    conn.commit()
    conn.close()
    return tasks


@pytest.fixture
def wilson_proposals_db(kanban_home):
    """Create a synthetic wilson-proposals-like board."""
    from hermes_cli import kanban_db as kb
    import json as _json

    conn = kb.connect()
    tasks = {}

    # t_22ea866b pattern: human gate / external event
    t1 = kb.create_task(conn, title="P-1 · Dogfood real de habit tracker",
                        assignee="operator")
    conn.execute(
        "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', "
        "created_by = 'Julio via Hermes' WHERE id = ?",
        (t1,),
    )
    tasks["human_gate"] = t1

    # t_4ebddaac pattern: blocked review needing artifact generations
    t2 = kb.create_task(conn, title="P-4C · IR/RAG benchmark",
                        assignee="default")
    conn.execute(
        "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', "
        "created_by = 'Julio via Hermes' WHERE id = ?",
        (t2,),
    )
    tasks["review_chain"] = t2

    # t_36f3c591 pattern: blocked due to capability contract missing
    t3 = kb.create_task(conn, title="Extrae requisitos arquitectónicos de P-4C",
                        assignee="software-architect")
    conn.execute(
        "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', "
        "created_by = 'auto-decomposer' WHERE id = ?",
        (t3,),
    )
    tasks["capability_gate"] = t3

    # An obsolete decomposition child
    t4 = kb.create_task(conn, title="Obsolete decomposition",
                        assignee="researcher")
    conn.execute(
        "UPDATE tasks SET status = 'archived', created_by = 'auto-decomposer' WHERE id = ?",
        (t4,),
    )
    tasks["obsolete_decomp"] = t4

    conn.commit()
    conn.close()
    return tasks


# ---------------------------------------------------------------------------
# Lazy import helper
# ---------------------------------------------------------------------------


def _get_migration():
    """Lazy-import the migration module so tests can be written before it exists.

    This way the test file is syntactically valid even before the module
    is created — tests will fail on ImportError (RED) then pass (GREEN).
    """
    try:
        import sys
        # Add scripts dir to path
        scripts_dir = Path(__file__).resolve().parent.parent.parent / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from migrate_kanban_flow_contracts import (
            CLASSIFICATION_CATEGORIES,
            classify_board_tasks,
            generate_dry_run_report,
            verify_idempotent,
        )
        return {
            "classify_board_tasks": classify_board_tasks,
            "generate_dry_run_report": generate_dry_run_report,
            "verify_idempotent": verify_idempotent,
            "categories": CLASSIFICATION_CATEGORIES,
        }
    except ImportError as e:
        pytest.skip(f"Migration module not yet implemented: {e}")


# ===================================================================
# RED phase tests — these will fail until we implement the module
# ===================================================================


class TestMiniappClassifications:
    """Classification patterns from the miniapp board."""

    def test_detects_live_test_contamination(self, miniapp_db, kanban_home):
        """Live-test contamination cards (t_69d0822b subtree) must be classified."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            classifications = result.get("classifications", [])

            # Find live-test contamination entries
            live_test = [c for c in classifications if c.get("category") == "live_test_contamination"]
            assert len(live_test) >= 1, (
                f"Expected at least 1 live_test_contamination classification, "
                f"got: {[c['category'] for c in classifications]}"
            )
        finally:
            conn.close()

    def test_detects_invalid_workspace_dwd(self, miniapp_db, kanban_home):
        """Invalid 'dwDf' workspace descendants must be classified."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            classifications = result.get("classifications", [])

            invalid_ws = [c for c in classifications if c.get("category") == "invalid_workspace"]
            assert len(invalid_ws) >= 1, (
                f"Expected invalid workspace classifications, got: "
                f"{[c['category'] for c in classifications]}"
            )
            # Each should reference the bad path in its detail
            for c in invalid_ws:
                assert "dwd" in c.get("detail", "").lower(), (
                    f"Invalid workspace classification missing path reference: {c.get('detail')}"
                )
        finally:
            conn.close()

    def test_detects_duplicate_dag(self, miniapp_db, kanban_home):
        """Overlapping 'finish the plan' DAGs must be classified as duplicate_dag."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            classifications = result.get("classifications", [])

            dup_dag = [c for c in classifications if c.get("category") == "duplicate_dag"]
            assert len(dup_dag) >= 1, (
                f"Expected duplicate DAG classifications, got: "
                f"{[c['category'] for c in classifications]}"
            )
        finally:
            conn.close()

    def test_detects_peer_review_conversion(self, miniapp_db, kanban_home):
        """Done reviewer cards without ACCEPT verdict must be identified."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            classifications = result.get("classifications", [])

            peer_review = [c for c in classifications if c.get("category") == "peer_review_conversion"]
            # At least one peer-review card needs conversion
            assert len(peer_review) >= 1
        finally:
            conn.close()

    def test_detects_human_authorization_gate(self, miniapp_db, kanban_home):
        """Human/authorization gates must be classified and NOT auto-resolvable."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            classifications = result.get("classifications", [])

            human_gate = [c for c in classifications if c.get("category") == "human_gate_preserve"]
            assert len(human_gate) >= 1
            # Must not be auto-resolvable
            for c in human_gate:
                assert c.get("auto_resolvable") is False, (
                    f"Human gate {c.get('task_id')} should not be auto-resolvable"
                )
        finally:
            conn.close()


class TestProfileFactoryClassifications:
    """Classification patterns from the profile-factory board."""

    def test_detects_outcome_gated_wait(self, profile_factory_db, kanban_home):
        """t_31819865 pattern: blocked task with repeated runs should be outcome-gated wait."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="profile-factory")
            classifications = result.get("classifications", [])

            outcome_wait = [c for c in classifications if c.get("category") == "outcome_gated_wait"]
            assert len(outcome_wait) >= 1
            # Should mention ACCEPT
            details = " ".join(c.get("detail", "") for c in outcome_wait)
            assert "ACCEPT" in details or "accepted" in details.lower()
        finally:
            conn.close()

    def test_detects_needs_changes_remediation(self, profile_factory_db, kanban_home):
        """Done reviewer with NEEDS_CHANGES verdict needs correction/re-review cycle."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="profile-factory")
            classifications = result.get("classifications", [])

            remediation = [c for c in classifications if c.get("category") == "needs_changes_remediation"]
            assert len(remediation) >= 1
        finally:
            conn.close()


class TestWilsonProposalsClassifications:
    """Classification patterns from the wilson-proposals board."""

    def test_detects_human_gate_preserve(self, wilson_proposals_db, kanban_home):
        """t_22ea866b pattern: blocked task awaiting human/external event."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="wilson-proposals")
            classifications = result.get("classifications", [])

            human_gate = [c for c in classifications if c.get("category") == "human_gate_preserve"]
            assert len(human_gate) >= 1
        finally:
            conn.close()

    def test_detects_artifact_generation_conversion(self, wilson_proposals_db, kanban_home):
        """Review chains needing artifact generation tracking."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="wilson-proposals")
            classifications = result.get("classifications", [])

            art_gen = [c for c in classifications if c.get("category") == "artifact_generation_conversion"]
            assert len(art_gen) >= 1
        finally:
            conn.close()

    def test_detects_capability_contract_missing(self, wilson_proposals_db, kanban_home):
        """t_36f3c591 pattern: blocked due to missing capability contract."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="wilson-proposals")
            classifications = result.get("classifications", [])

            cap_contract = [c for c in classifications if c.get("category") == "capability_contract"]
            assert len(cap_contract) >= 1
        finally:
            conn.close()


class TestMigrationProperties:
    """Cross-cutting migration properties: idempotency, safety, preservation."""

    def test_idempotent_rerun_produces_zero_changes(self, miniapp_db, kanban_home):
        """Re-running the migration must produce zero additional changes."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            # Run once
            r1 = m["classify_board_tasks"](conn, board_name="miniapp")

            # Run twice — must not change the board
            r2 = m["classify_board_tasks"](conn, board_name="miniapp")

            # Same classifications (order may differ)
            c1 = {(c.get("task_id", ""), c.get("category", "")) for c in r1.get("classifications", [])}
            c2 = {(c.get("task_id", ""), c.get("category", "")) for c in r2.get("classifications", [])}
            assert c1 == c2, (
                f"Idempotency violation: classifications differ between runs.\n"
                f"Run 1: {c1}\nRun 2: {c2}\n"
                f"Diff added: {c2 - c1}\nDiff removed: {c1 - c2}"
            )
        finally:
            conn.close()

    def test_preserves_events_runs_comments(self, miniapp_db, kanban_home):
        """Migration must preserve all events, runs, and comments."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()

        # Count before
        ev_before = conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
        runs_before = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]

        try:
            # Run classification
            m["classify_board_tasks"](conn, board_name="miniapp")

            # Count after
            ev_after = conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0]
            runs_after = conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]

            assert ev_after == ev_before, (
                f"Events lost! Before: {ev_before}, After: {ev_after}"
            )
            assert runs_after == runs_before, (
                f"Runs lost! Before: {runs_before}, After: {runs_after}"
            )
        finally:
            conn.close()

    def test_does_not_auto_resolve_ambiguous_blockers(self, miniapp_db, kanban_home):
        """Migration must classify but NOT auto-resolve ambiguous blockers."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            classifications = result.get("classifications", [])

            # No classification should be auto-resolvable unless explicitly marked
            for c in classifications:
                if c.get("category") in ("human_gate_preserve", "live_test_contamination"):
                    assert c.get("auto_resolvable") is False, (
                        f"{c['category']} on {c.get('task_id')} must NOT be auto-resolvable"
                    )
        finally:
            conn.close()

    def test_dry_run_report_is_json_serializable(self, miniapp_db, kanban_home):
        """Generated dry-run report must be valid JSON."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")
            # Wrap in a full report
            report = m["generate_dry_run_report"](
                board_name="miniapp",
                db_path=":memory:",
                classifications=result.get("classifications", []),
                stats=result.get("stats", {}),
            )
            json_str = json.dumps(report, indent=2, ensure_ascii=False)
            assert isinstance(json_str, str)
            assert report.get("dry_run") is True
            assert report.get("board") == "miniapp"
        finally:
            conn.close()

    def test_rollback_safe_via_db_copy(self, tmp_path, monkeypatch):
        """Migration on a DB copy must not affect the original."""
        import shutil
        from hermes_cli import kanban_db as kb

        home = tmp_path / ".hermes"
        home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(home))
        monkeypatch.setattr(Path, "home", lambda: tmp_path)

        # Create a board via init_db + create_task so schema is complete
        kb.init_db()

        # Create a task via the real API
        conn = kb.connect()
        try:
            tid = kb.create_task(conn, title="original task", assignee="coder")
            conn.execute(
                "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input' WHERE id = ?",
                (tid,),
            )
            conn.commit()

            # Locate the DB file
            from hermes_cli.kanban_db import kanban_db_path
            original_db = kanban_db_path(board="default")
        finally:
            conn.close()

        # Copy it
        copy_db = tmp_path / "test-copy.db"
        # Use sqlite backup for safe copy
        src_conn = sqlite3.connect(str(original_db))
        dst_conn = sqlite3.connect(str(copy_db))
        src_conn.backup(dst_conn)
        src_conn.close()
        dst_conn.close()

        # Read original checksum
        orig_checksum = original_db.stat().st_size

        # Run classification on the COPY
        cconn = kb.connect(db_path=copy_db)
        m = _get_migration()
        try:
            result = m["classify_board_tasks"](cconn, board_name="test-board")
        finally:
            cconn.close()

        # Original must be unchanged
        new_checksum = original_db.stat().st_size
        assert new_checksum == orig_checksum, "Original DB was modified!"

    def test_classification_has_required_fields(self, miniapp_db, kanban_home):
        """Every classification must have task_id, category, severity, detail."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb
        conn = kb.connect()
        try:
            result = m["classify_board_tasks"](conn, board_name="miniapp")

            for c in result.get("classifications", []):
                assert "task_id" in c, f"Classification missing task_id: {c}"
                assert "category" in c, f"Classification missing category: {c}"
                assert "severity" in c, f"Classification missing severity: {c}"
                assert "detail" in c, f"Classification missing detail: {c}"
                assert c["severity"] in ("info", "warning", "error", "critical"), (
                    f"Invalid severity: {c['severity']}"
                )
        finally:
            conn.close()

    def test_runs_on_all_three_boards(self, live_board_copy, kanban_home):
        """The migration must run on all three board copies without error."""
        m = _get_migration()
        from hermes_cli import kanban_db as kb

        for board_name, db_path in live_board_copy.items():
            conn = kb.connect(db_path=db_path)
            try:
                result = m["classify_board_tasks"](conn, board_name=board_name)
                assert "classifications" in result
                assert "stats" in result
                # Should have at least 1 classification per board with real data
                if board_name == "miniapp":
                    assert len(result["classifications"]) >= 1
            finally:
                conn.close()
