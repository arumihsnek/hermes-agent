"""Regression coverage for transactionally event-driven dependency waits."""

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


def _running(conn, title: str, *, assignee: str = "worker") -> str:
    task_id = kb.create_task(conn, title=title, assignee=assignee)
    assert kb.claim_task(conn, task_id, claimer="worker") is not None
    return task_id


def _rerun(conn, task_id: str) -> None:
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status='ready', completed_at=NULL WHERE id=?",
            (task_id,),
        )
    assert kb.claim_task(conn, task_id, claimer="worker") is not None


def _wait_entry(task_id: str, **predicate: object) -> dict:
    return {"task_id": task_id, **predicate}


def test_dependency_wait_requires_predicate_before_mutating_state(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent")
        child = _running(conn, "child")

        with pytest.raises(ValueError, match="structured.*predicate|conditional task_links"):
            kb.block_task(conn, child, reason="free text is not a predicate", kind="dependency")
        assert kb.get_task(conn, child).status == "running"
        assert kb.get_task(conn, child).gate_payload is None

        kb.link_tasks(conn, parent, child)  # legacy unconditional edge is not derivable
        with pytest.raises(ValueError, match="structured.*predicate|conditional task_links"):
            kb.block_task(conn, child, reason="still ambiguous", kind="dependency")
        assert kb.get_task(conn, child).status == "running"


def test_dependency_wait_rejects_removed_revision_field_before_mutation(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent")
        child = _running(conn, "child")

        with pytest.raises(ValueError, match="unknown dependency wait_for fields"):
            kb.block_task(
                conn,
                child,
                reason="removed API must not be persisted unused",
                kind="dependency",
                wait_for=[{
                    "task_id": parent,
                    "required_status": "done",
                    "wait_on_revision": 1,
                }],
            )

        task = kb.get_task(conn, child)
        assert task.status == "running"
        assert task.gate_payload is None


def test_dependency_wait_derives_canonical_predicates_from_conditional_links(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        first = kb.create_task(conn, title="review one")
        second = kb.create_task(conn, title="review two")
        child = _running(conn, "integrate")
        kb.link_tasks(conn, first, child, required_outcomes=["accept"])
        kb.link_tasks(
            conn,
            second,
            child,
            required_status="done",
            required_artifact_generation=2,
        )

        assert kb.block_task(conn, child, reason="display only", kind="dependency")
        waiting = kb.get_task(conn, child)
        assert waiting.status == "blocked"
        assert waiting.gate_type == "dependency"
        assert waiting.gate_payload["wait_for"] == sorted(
            [
                {
                    "task_id": first,
                    "observed_event_id": 0,
                    "observed_fingerprint": {
                        "status": "ready",
                        "outcome": None,
                        "artifact_generation": None,
                    },
                    "required_status": "done",
                    "required_outcomes": ["accept"],
                    "required_artifact_generation": None,
                },
                {
                    "task_id": second,
                    "observed_event_id": 0,
                    "observed_fingerprint": {
                        "status": "ready",
                        "outcome": None,
                        "artifact_generation": None,
                    },
                    "required_status": "done",
                    "required_outcomes": [],
                    "required_artifact_generation": 2,
                },
            ],
            key=lambda item: item["task_id"],
        )
        assert not kb._has_sticky_block(conn, child)


def test_explicit_multiple_waits_require_full_predicate_set(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        first = _running(conn, "review one")
        second = _running(conn, "review two")
        child = _running(conn, "integrate")
        kb.complete_task(conn, first, outcome="needs_changes")
        kb.complete_task(conn, second, outcome="needs_changes")

        assert kb.block_task(
            conn,
            child,
            reason="both reviews must accept",
            kind="dependency",
            wait_for=[
                _wait_entry(first, required_outcomes=["accept"]),
                _wait_entry(second, required_outcomes=["accept"]),
            ],
        )
        observed = kb.get_task(conn, child).gate_payload["wait_for"]
        assert all(item["observed_event_id"] > 0 for item in observed)

        _rerun(conn, first)
        kb.complete_task(conn, first, outcome="accept")
        assert kb.get_task(conn, child).status == "blocked"

        _rerun(conn, second)
        kb.complete_task(conn, second, outcome="accept")
        woke = kb.get_task(conn, child)
        assert woke.status == "ready"
        assert woke.gate_type is None
        assert woke.gate_payload is None
        wake_events = [e for e in kb.list_events(conn, child) if e.kind == "dependency_woke"]
        assert len(wake_events) == 1
        assert kb.recompute_ready(conn) == 0
        assert len([e for e in kb.list_events(conn, child) if e.kind == "dependency_woke"]) == 1


def test_100_real_dispatch_ticks_do_not_poll_or_spawn_unchanged_wait(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "review")
        child = _running(conn, "integrate")
        kb.complete_task(conn, parent, outcome="needs_changes")
        kb.block_task(
            conn,
            child,
            reason="waiting for ACCEPT",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_outcomes=["accept"])],
        )

        spawned: list[str] = []

        def spawn(task, workspace, board=None):
            spawned.append(task.id)
            return 123

        for _ in range(101):
            result = kb.dispatch_once(conn, spawn_fn=spawn)
            assert result.spawned == []
        assert spawned == []
        assert kb.get_task(conn, child).status == "blocked"


def test_irrelevant_upstream_event_does_not_change_wait_fingerprint(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="review")
        child = _running(conn, "integrate")
        kb.block_task(
            conn,
            child,
            reason="waiting for ACCEPT",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_outcomes=["accept"])],
        )
        waiting = kb.get_task(conn, child)
        assert waiting is not None
        assert waiting.gate_payload is not None
        before = waiting.gate_payload["wait_for"][0]

        kb.add_comment(conn, parent, "operator", "still investigating")
        waiting = kb.get_task(conn, child)
        assert waiting is not None
        assert waiting.gate_payload is not None
        after = waiting.gate_payload["wait_for"][0]

        assert after == before
        assert waiting.status == "blocked"
        assert not [
            event for event in kb.list_events(conn, child) if event.kind == "dependency_woke"
        ]


def test_historical_needs_changes_then_new_accept_generation_wakes_once(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda profile: True)
    with kb.connect_closing() as conn:
        parent = _running(conn, "review")
        child = _running(conn, "implement")
        kb.complete_task(conn, parent, outcome="needs_changes", result="fix it")
        kb.block_task(
            conn,
            child,
            reason="review must accept a newer generation",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_outcomes=["accept"])],
        )

        calls: list[str] = []

        def spawn(task, workspace, board=None):
            calls.append(task.id)
            return 321

        for _ in range(100):
            kb.dispatch_once(conn, spawn_fn=spawn)
        assert calls == []

        _rerun(conn, parent)
        kb.complete_task(conn, parent, outcome="accept", result="accepted")
        assert kb.get_task(conn, child).status == "ready"
        kb.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [child]
        assert kb.get_task(conn, child).status == "running"
        for _ in range(3):
            kb.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [child]


def test_artifact_generation_event_wakes_waiter(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="artifact producer")
        kb.complete_task(conn, parent)
        child = _running(conn, "artifact consumer")
        kb.block_task(
            conn,
            child,
            reason="need artifact generation 2",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_artifact_generation=2)],
        )

        assert kb.record_artifact_generation(conn, parent, 1)
        assert kb.get_task(conn, child).status == "blocked"
        assert kb.record_artifact_generation(conn, parent, 2)
        assert kb.get_task(conn, child).status == "ready"
        artifact_events = [
            e for e in kb.list_events(conn, parent) if e.kind == "artifact_updated"
        ]
        assert [e.payload["artifact_generation"] for e in artifact_events] == [1, 2]


def test_duplicate_artifact_generation_does_not_emit_or_wake(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="artifact producer")
        assert kb.record_artifact_generation(conn, parent, 2)
        child = _running(conn, "artifact consumer")
        kb.block_task(
            conn,
            child,
            reason="need artifact generation 2 to change",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_artifact_generation=2)],
        )
        before_events = [
            e for e in kb.list_events(conn, parent) if e.kind == "artifact_updated"
        ]

        assert not kb.record_artifact_generation(conn, parent, 2)

        assert kb.get_task(conn, child).status == "blocked"
        assert [
            e for e in kb.list_events(conn, parent) if e.kind == "artifact_updated"
        ] == before_events
        assert not [
            e for e in kb.list_events(conn, child) if e.kind == "dependency_woke"
        ]


def test_outcome_change_event_wakes_waiter(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "review outcome")
        child = _running(conn, "outcome consumer")
        kb.complete_task(conn, parent, outcome="needs_changes")
        kb.block_task(
            conn,
            child,
            reason="need a revised ACCEPT outcome",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_outcomes=["accept"])],
        )

        assert kb.record_task_outcome(conn, parent, "accept")
        assert kb.get_task(conn, child).status == "ready"
        changed = [e for e in kb.list_events(conn, parent) if e.kind == "outcome_changed"]
        assert len(changed) == 1
        pl = changed[0].payload
        assert pl is not None
        assert pl.get("outcome") == "accept"


def test_artifact_change_does_not_wake_outcome_only_waiter(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "review outcome")
        child = _running(conn, "outcome consumer")
        kb.complete_task(conn, parent, outcome="accept")
        kb.block_task(
            conn,
            child,
            reason="need a revised ACCEPT outcome",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_outcomes=["accept"])],
        )

        assert kb.record_artifact_generation(conn, parent, 1)

        assert kb.get_task(conn, child).status == "blocked"
        assert not [
            event for event in kb.list_events(conn, child) if event.kind == "dependency_woke"
        ]


def test_outcome_change_does_not_wake_artifact_only_waiter(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "artifact producer")
        child = _running(conn, "artifact consumer")
        assert kb.complete_task(conn, parent)
        assert kb.record_artifact_generation(conn, parent, 2)
        kb.block_task(
            conn,
            child,
            reason="need a new generation 2 artifact",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_artifact_generation=2)],
        )

        assert kb.record_task_outcome(conn, parent, "accept")

        task = kb.get_task(conn, child)
        assert task is not None and task.status == "blocked"
        assert not [
            event for event in kb.list_events(conn, child) if event.kind == "dependency_woke"
        ]


def test_parent_event_and_waiter_wake_roll_back_together(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "review")
        child = _running(conn, "integrate")
        kb.complete_task(conn, parent, outcome="needs_changes")
        kb.block_task(
            conn,
            child,
            reason="need accept",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_outcomes=["accept"])],
        )
        before_completed = len(
            [e for e in kb.list_events(conn, parent) if e.kind == "completed"]
        )
        _rerun(conn, parent)

        def injected_failure(*args, **kwargs):
            raise RuntimeError("fault after upstream event")

        monkeypatch.setattr(kb, "_wake_dependency_waiters_for_task", injected_failure)
        with pytest.raises(RuntimeError, match="fault after upstream event"):
            kb.complete_task(conn, parent, outcome="accept")

        parent_after = kb.get_task(conn, parent)
        assert parent_after.status == "running"
        assert parent_after.outcome == "needs_changes"
        assert kb.get_task(conn, child).status == "blocked"
        assert len([e for e in kb.list_events(conn, parent) if e.kind == "completed"]) == before_completed
        assert not [e for e in kb.list_events(conn, child) if e.kind == "dependency_woke"]


@pytest.mark.parametrize(
    "gate_type",
    ["human_decision", "external_event", "capability", "clarification"],
)
def test_non_dependency_typed_gates_never_dispatch_while_unchanged(
    kanban_home: Path, gate_type: str,
) -> None:
    with kb.connect_closing() as conn:
        task_id = kb.create_task(
            conn,
            title=f"waiting on {gate_type}",
            assignee="worker",
            initial_status="blocked",
            gate_type=gate_type,
            gate_payload={"reason": "unchanged"},
        )
        spawned: list[str] = []
        for _ in range(3):
            kb.dispatch_once(
                conn,
                spawn_fn=lambda task, workspace, board=None: spawned.append(task.id),
            )
        assert spawned == []
        assert kb.get_task(conn, task_id).status == "blocked"


def test_claim_cannot_claim_blocked_dependency_wait(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent")
        child = _running(conn, "child")
        kb.block_task(
            conn,
            child,
            reason="wait",
            kind="dependency",
            wait_for=[_wait_entry(parent, required_status="done")],
        )
        assert kb.claim_task(conn, child, claimer="other") is None
        assert kb.get_task(conn, child).status == "blocked"


def test_transient_block_is_not_persisted_as_external_event_gate(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        task_id = _running(conn, "retryable")
        assert kb.block_task(conn, task_id, reason="flaky", kind="transient")
        task = kb.get_task(conn, task_id)
        assert task.status == "blocked"
        assert task.gate_type is None


def test_dependency_wait_tool_schema_uses_canonical_wait_for_only() -> None:
    from tools.kanban_tools import KANBAN_BLOCK_SCHEMA

    properties = KANBAN_BLOCK_SCHEMA["parameters"]["properties"]
    assert "wait_for" in properties
    assert properties["wait_for"]["type"] == "array"
    wait_properties = properties["wait_for"]["items"]["properties"]
    assert {
        "task_id",
        "required_status",
        "required_outcomes",
        "required_artifact_generation",
    } <= set(wait_properties)
    assert "wait_on_revision" not in wait_properties
    assert {
        "wait_on_task_id",
        "wait_on_event_id",
        "wait_on_revision",
        "required_status",
        "required_outcomes",
        "required_artifact_generation",
    }.isdisjoint(properties)
