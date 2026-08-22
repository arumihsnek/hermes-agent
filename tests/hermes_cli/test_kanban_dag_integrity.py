import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def conn(tmp_path):
    with kb.connect(tmp_path / "kanban.db") as connection:
        yield connection


def test_archived_parent_is_fail_closed_and_historical_edge_survives(conn):
    parent = kb.create_task(conn, title="S-RELEASE-ACCEPT", assignee="reviewer")
    child = kb.create_task(conn, title="V4-CUT2", assignee="worker", parents=[parent])
    assert kb.archive_task(conn, parent) is True

    eligibility = kb.get_dispatch(conn, child)
    assert eligibility.eligible is False
    assert eligibility.failures[0].code == "parent_archived_unsatisfied"
    assert kb.get_task(conn, child).status == "todo"
    assert conn.execute(
        "SELECT 1 FROM task_links WHERE parent_id = ? AND child_id = ?",
        (parent, child),
    ).fetchone() is not None


def test_superseded_parent_requires_explicit_accepted_replacement(conn):
    parent = kb.create_task(conn, title="obsolete", assignee="reviewer")
    child = kb.create_task(conn, title="release", assignee="worker", parents=[parent])
    conn.execute("UPDATE tasks SET status = 'superseded' WHERE id = ?", (parent,))
    conn.commit()

    eligibility = kb.get_dispatch(conn, child)
    assert eligibility.eligible is False
    assert eligibility.failures[0].code == "superseded_without_replacement"


def test_supersession_mapping_releases_only_after_accept(conn):
    parent = kb.create_task(conn, title="obsolete", assignee="reviewer")
    replacement = kb.create_task(conn, title="replacement", assignee="reviewer")
    child = kb.create_task(conn, title="release", assignee="worker", parents=[parent])

    assert kb.supersede_task(conn, parent, replacement, actor="test") is True
    assert kb.claim_task(conn, replacement) is not None
    assert kb.complete_task(conn, replacement, verdict="NEEDS_CHANGES") is True
    blocked = kb.get_dispatch(conn, child)
    assert blocked.eligible is False
    assert blocked.failures[0].code == "parent_verdict_not_accepted"

    conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (replacement,))
    conn.commit()
    assert kb.claim_task(conn, replacement) is not None
    assert kb.complete_task(conn, replacement, verdict="ACCEPT") is True
    assert kb.get_dispatch(conn, child).eligible is True
    assert conn.execute(
        "SELECT 1 FROM task_links WHERE parent_id = ? AND child_id = ?",
        (parent, child),
    ).fetchone() is not None


def test_archived_historical_edge_needs_explicit_resolution(conn):
    archived = kb.create_task(conn, title="historical", assignee="reviewer")
    replacement = kb.create_task(conn, title="accepted replacement", assignee="reviewer")
    child = kb.create_task(conn, title="release", assignee="worker", parents=[archived])
    assert kb.archive_task(conn, archived) is True
    assert kb.resolve_archived_parent(conn, archived, replacement, actor="test") is True

    assert kb.claim_task(conn, replacement) is not None
    assert kb.complete_task(conn, replacement, verdict="ACCEPT") is True
    assert kb.get_dispatch(conn, child).eligible is True


def test_fixture_cleanup_archives_only_production_context(conn):
    fixture = kb.create_task(
        conn,
        title="child task",
        assignee=None,
        created_by=None,
        tenant="pf",
    )
    conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (fixture,))
    conn.commit()
    assert kb.cleanup_synthetic_fixtures(conn, fixture_context=True) == []
    assert kb.get_task(conn, fixture).status == "todo"
    assert kb.cleanup_synthetic_fixtures(conn, fixture_context=False) == [fixture]
    assert kb.get_task(conn, fixture).status == "archived"
