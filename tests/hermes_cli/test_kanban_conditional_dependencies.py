from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def test_dependency_predicate_checks_status_outcome_and_generation(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="produce")
        child = kb.create_task(conn, title="consume")
        kb.link_tasks(
            conn,
            parent,
            child,
            required_status="done",
            required_outcomes=["accept"],
            required_artifact_generation=2,
        )
        kb.complete_task(conn, parent, outcome="accept")
        assert not kb.dependency_is_satisfied(conn, parent, child)
        conn.execute("UPDATE tasks SET artifact_generation = 2 WHERE id = ?", (parent,))
        assert kb.dependency_is_satisfied(conn, parent, child)


def test_link_tasks_demotes_ready_for_unsatisfied_conditional_parent(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.complete_task(conn, parent, outcome="needs_changes")
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        assert kb.get_task(conn, child).status == "todo"


def test_claim_task_rechecks_conditional_dependency(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        kb.complete_task(conn, parent, outcome="needs_changes")
        assert kb.claim_task(conn, child) is None
        assert kb.get_task(conn, child).status == "todo"


def test_manual_promote_obeys_conditional_dependency(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes")
        ok, error = kb.promote_task(conn, child, actor="operator")
        assert not ok
        assert error and parent in error
        assert kb.get_task(conn, child).status == "todo"


def test_unblock_task_obeys_conditional_dependency(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="needs_changes")
        conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (child,))
        assert kb.unblock_task(conn, child)
        assert kb.get_task(conn, child).status == "todo"


def test_relink_with_different_predicates_fails_closed(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child)

        with pytest.raises(ValueError, match="already exists with different predicates"):
            kb.link_tasks(conn, parent, child, required_outcomes=["accept"])

        edge = conn.execute(
            "SELECT required_status, required_outcomes, "
            "required_artifact_generation FROM task_links "
            "WHERE parent_id = ? AND child_id = ?",
            (parent, child),
        ).fetchone()
        assert tuple(edge) == (None, None, None)
        events = [
            event for event in kb.list_events(conn, child)
            if event.kind == "linked"
        ]
        assert len(events) == 1
        assert events[0].payload["conditional"] is False


def test_identical_normalized_relink_is_idempotent(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(
            conn,
            parent,
            child,
            required_status=" DONE ",
            required_outcomes=[" Accept ", "NEEDS_CHANGES"],
            required_artifact_generation=0,
        )
        kb.link_tasks(
            conn,
            parent,
            child,
            required_status="done",
            required_outcomes=["accept", "needs_changes"],
            required_artifact_generation=0,
        )

        edge = conn.execute(
            "SELECT required_status, required_outcomes, "
            "required_artifact_generation FROM task_links "
            "WHERE parent_id = ? AND child_id = ?",
            (parent, child),
        ).fetchone()
        assert edge["required_status"] == "done"
        assert json.loads(edge["required_outcomes"]) == ["accept", "needs_changes"]
        assert edge["required_artifact_generation"] == 0
        linked = [
            event for event in kb.list_events(conn, child)
            if event.kind == "linked"
        ]
        assert all(event.payload["conditional"] is True for event in linked)


def test_relink_normalizes_semantically_identical_legacy_predicates(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        legacy_predicates = (" DONE ", '[" needs_changes ", "ACCEPT"]', 0)
        conn.execute(
            "INSERT INTO task_links "
            "(parent_id, child_id, required_status, required_outcomes, "
            "required_artifact_generation) VALUES (?, ?, ?, ?, ?)",
            (parent, child, *legacy_predicates),
        )

        kb.link_tasks(
            conn,
            parent,
            child,
            required_status="done",
            required_outcomes=["accept", "needs_changes"],
            required_artifact_generation=0,
        )

        edge = conn.execute(
            "SELECT required_status, required_outcomes, "
            "required_artifact_generation FROM task_links "
            "WHERE parent_id = ? AND child_id = ?",
            (parent, child),
        ).fetchone()
        assert tuple(edge) == legacy_predicates
        linked = [
            event
            for event in kb.list_events(conn, child)
            if event.kind == "linked"
        ]
        assert len(linked) == 1
        pl = linked[0].payload
        assert pl is not None
        # The payload now includes actor provenance fields; check subset.
        for k, v in {
            "parent": parent,
            "child": child,
            "conditional": True,
            "required_status": "done",
            "required_outcomes": ["accept", "needs_changes"],
            "required_artifact_generation": 0,
        }.items():
            assert pl.get(k) == v, f"payload.{k} mismatch: {pl}"


@pytest.mark.parametrize(
    "legacy_predicates",
    [
        ("unknown", '["accept"]', 0),
        ("done", "not-json", 0),
        ("done", '"accept"', 0),
        ("done", "[]", 0),
        ("done", '["accept", "unknown"]', 0),
        ("done", '["accept"]', -1),
    ],
)
def test_relink_rejects_invalid_legacy_predicates_without_overwriting(
    kanban_home, legacy_predicates,
):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        conn.execute(
            "INSERT INTO task_links "
            "(parent_id, child_id, required_status, required_outcomes, "
            "required_artifact_generation) VALUES (?, ?, ?, ?, ?)",
            (parent, child, *legacy_predicates),
        )

        with pytest.raises(ValueError, match="stored predicates.*invalid"):
            kb.link_tasks(
                conn,
                parent,
                child,
                required_status="done",
                required_outcomes=["accept"],
                required_artifact_generation=0,
            )

        edge = conn.execute(
            "SELECT required_status, required_outcomes, "
            "required_artifact_generation FROM task_links "
            "WHERE parent_id = ? AND child_id = ?",
            (parent, child),
        ).fetchone()
        assert tuple(edge) == legacy_predicates
        assert not [
            event
            for event in kb.list_events(conn, child)
            if event.kind == "linked"
        ]


@pytest.mark.parametrize("required_outcomes", ["accept", b"accept"])
def test_link_rejects_scalar_required_outcomes(kanban_home, required_outcomes):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        with pytest.raises(ValueError, match="required_outcomes"):
            kb.link_tasks(conn, parent, child, required_outcomes=required_outcomes)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("required_status", ""),
        ("required_status", "unknown"),
        ("required_status", 7),
        ("required_outcomes", [""]),
        ("required_outcomes", ["unknown"]),
        ("required_outcomes", [7]),
        ("required_artifact_generation", True),
        ("required_artifact_generation", 1.5),
        ("required_artifact_generation", -1),
    ],
)
def test_link_rejects_invalid_predicates(kanban_home, field, value):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        with pytest.raises(ValueError, match=field):
            kb.link_tasks(conn, parent, child, **{field: value})


@pytest.mark.parametrize(
    "stored",
    [
        "not-json",
        '{"accept": false}',
        '"accept"',
        "[]",
        '["accept", 7]',
        '["accept", ""]',
        '["accept", "unknown"]',
    ],
)
def test_dependency_fails_closed_for_malformed_stored_outcomes(
    kanban_home, stored,
):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="accept")
        conn.execute(
            "UPDATE task_links SET required_outcomes = ? "
            "WHERE parent_id = ? AND child_id = ?",
            (stored, parent, child),
        )
        assert not kb.dependency_is_satisfied(conn, parent, child)


def test_dependency_normalizes_stored_parent_outcome(kanban_home):
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="review")
        child = kb.create_task(conn, title="integrate")
        kb.link_tasks(conn, parent, child, required_outcomes=["accept"])
        kb.complete_task(conn, parent, outcome="accept")
        conn.execute(
            "UPDATE tasks SET outcome = '  AcCePt  ' WHERE id = ?",
            (parent,),
        )
        assert kb.dependency_is_satisfied(conn, parent, child)


def test_joined_dependency_fetch_fails_closed_for_dangling_edge(kanban_home):
    with kb.connect() as conn:
        child = kb.create_task(conn, title="integrate")
        conn.execute(
            "INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)",
            ("t_missing", child),
        )
        conn.execute("UPDATE tasks SET status = 'todo' WHERE id = ?", (child,))

        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, child).status == "todo"
