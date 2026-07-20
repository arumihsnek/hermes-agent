"""Review regressions for safe, indexed, fail-closed dependency gates."""

from __future__ import annotations

import json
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


def _running(conn, title: str) -> str:
    task_id = kb.create_task(conn, title=title, assignee="worker")
    assert kb.claim_task(conn, task_id, claimer="worker") is not None
    return task_id


def _wait(task_id: str, **predicate: object) -> dict:
    return {"task_id": task_id, **predicate}


def test_generic_unblock_rejects_dependency_gate_without_mutation_or_event(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent")
        child = _running(conn, "child")
        kb.block_task(
            conn, child, reason="wait", kind="dependency",
            wait_for=[_wait(parent, required_status="done")],
        )
        before = kb.get_task(conn, child)
        before_events = kb.list_events(conn, child)

        assert not kb.unblock_task(conn, child)

        after = kb.get_task(conn, child)
        assert before is not None and after is not None
        assert (after.status, after.gate_type, after.gate_payload) == (
            before.status, before.gate_type, before.gate_payload,
        )
        assert kb.list_events(conn, child) == before_events


def test_artifact_generation_is_monotonic(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        task_id = kb.create_task(conn, title="artifact producer")
        assert kb.record_artifact_generation(conn, task_id, 3)

        assert not kb.record_artifact_generation(conn, task_id, 2)

        task = kb.get_task(conn, task_id)
        assert task is not None and task.artifact_generation == 3
        artifact_events = [
            event for event in kb.list_events(conn, task_id)
            if event.kind == "artifact_updated"
        ]
        assert [event.payload["artifact_generation"] for event in artifact_events] == [3]


def test_complete_records_artifact_generation_and_wakes_atomically(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "artifact producer")
        child = _running(conn, "artifact consumer")
        kb.block_task(
            conn, child, reason="need generation 4", kind="dependency",
            wait_for=[_wait(parent, required_artifact_generation=4)],
        )

        assert kb.complete_task(conn, parent, artifact_generation=4)

        parent_task = kb.get_task(conn, parent)
        child_task = kb.get_task(conn, child)
        assert parent_task is not None and parent_task.artifact_generation == 4
        assert child_task is not None and child_task.status == "ready"
        ordered = [
            event.kind for event in kb.list_events(conn, parent)
            if event.kind in {"artifact_updated", "completed"}
        ]
        assert ordered == ["artifact_updated", "completed"]
        assert len([
            event for event in kb.list_events(conn, child)
            if event.kind == "dependency_woke"
        ]) == 1


def test_complete_rejects_non_monotonic_artifact_generation_without_completing(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        task_id = _running(conn, "artifact producer")
        assert kb.record_artifact_generation(conn, task_id, 4)

        with pytest.raises(ValueError, match="greater than current"):
            kb.complete_task(conn, task_id, artifact_generation=4)

        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "running"
        assert not [
            event for event in kb.list_events(conn, task_id)
            if event.kind == "completed"
        ]


def test_structural_parent_finishing_last_rechecks_explicit_wait(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        watched = _running(conn, "watched review")
        structural = _running(conn, "unconditional parent")
        child = _running(conn, "consumer")
        kb.link_tasks(conn, structural, child)
        kb.block_task(
            conn, child, reason="review plus structural parent", kind="dependency",
            wait_for=[_wait(watched, required_outcomes=["accept"])],
        )

        kb.complete_task(conn, watched, outcome="accept")
        blocked = kb.get_task(conn, child)
        assert blocked is not None and blocked.status == "blocked"
        kb.complete_task(conn, structural)

        ready = kb.get_task(conn, child)
        assert ready is not None and ready.status == "ready"
        assert len([
            event for event in kb.list_events(conn, child)
            if event.kind == "dependency_woke"
        ]) == 1


def test_archiving_structural_parent_can_wake_dependency_wait(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        watched = _running(conn, "watched review")
        structural = kb.create_task(conn, title="legacy parent")
        child = _running(conn, "consumer")
        kb.link_tasks(conn, structural, child)
        kb.block_task(
            conn, child, reason="review plus legacy parent", kind="dependency",
            wait_for=[_wait(watched, required_outcomes=["accept"])],
        )
        kb.complete_task(conn, watched, outcome="accept")

        assert kb.archive_task(conn, structural)

        ready = kb.get_task(conn, child)
        assert ready is not None and ready.status == "ready"
        assert len([
            event for event in kb.list_events(conn, child)
            if event.kind == "dependency_woke"
        ]) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": 0,
            "required_status": "done", "required_outcomes": [],
            "required_artifact_generation": None, "unknown": True,
        }]},
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": True,
            "required_status": "done", "required_outcomes": [],
            "required_artifact_generation": None,
        }]},
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": 0,
            "required_status": "done", "required_outcomes": "accept",
            "required_artifact_generation": None,
        }]},
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": 0,
            "required_status": None, "required_outcomes": [],
            "required_artifact_generation": None,
        }]},
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": 0,
            "required_status": "done", "required_outcomes": [],
        }]},
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": 0,
            "observed_fingerprint": {
                "status": [], "outcome": None, "artifact_generation": None,
            },
            "required_status": "done", "required_outcomes": [],
            "required_artifact_generation": None,
        }]},
        {"wait_for": [{
            "task_id": "{parent}", "observed_event_id": 0,
            "observed_fingerprint": {
                "status": "ready", "outcome": {}, "artifact_generation": None,
            },
            "required_status": "done", "required_outcomes": [],
            "required_artifact_generation": None,
        }]},
    ],
    ids=[
        "unknown-field", "bool-observed-id", "wrong-outcomes-type", "no-predicate",
        "missing-field", "unhashable-fingerprint-status", "unhashable-fingerprint-outcome",
    ],
)
def test_malformed_persisted_waiter_fails_closed_without_poisoning_upstream(
    kanban_home: Path, payload: dict,
) -> None:
    with kb.connect_closing() as conn:
        parent = _running(conn, "upstream")
        waiter = kb.create_task(conn, title="malformed waiter", initial_status="blocked")
        raw = json.dumps(payload).replace("{parent}", parent)
        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET gate_type='dependency', gate_payload=? WHERE id=?",
                (raw, waiter),
            )
            conn.execute(
                "INSERT OR IGNORE INTO dependency_wait_watchers "
                "(upstream_task_id, waiter_task_id) VALUES (?, ?)",
                (parent, waiter),
            )

        assert kb.complete_task(conn, parent, outcome="accept")

        upstream = kb.get_task(conn, parent)
        malformed = kb.get_task(conn, waiter)
        assert upstream is not None and upstream.status == "done"
        assert malformed is not None and malformed.status == "blocked"
        assert malformed.gate_type == "dependency"
        assert not [
            event for event in kb.list_events(conn, waiter)
            if event.kind == "dependency_woke"
        ]


def test_dependency_watcher_index_routes_only_related_waiters(
    kanban_home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with kb.connect_closing() as conn:
        related_parent = _running(conn, "related")
        unrelated_parent = _running(conn, "unrelated")
        related = _running(conn, "related waiter")
        unrelated = _running(conn, "unrelated waiter")
        kb.block_task(
            conn, related, reason="related", kind="dependency",
            wait_for=[_wait(related_parent, required_status="done")],
        )
        kb.block_task(
            conn, unrelated, reason="unrelated", kind="dependency",
            wait_for=[_wait(unrelated_parent, required_status="done")],
        )
        seen: list[str] = []
        original = kb._load_dependency_wait_payload

        def tracking_loader(conn, waiter_id, raw_payload):
            seen.append(waiter_id)
            return original(conn, waiter_id, raw_payload)

        monkeypatch.setattr(kb, "_load_dependency_wait_payload", tracking_loader)

        kb.complete_task(conn, related_parent)

        assert seen == [related]
        related_task = kb.get_task(conn, related)
        unrelated_task = kb.get_task(conn, unrelated)
        assert related_task is not None and related_task.status == "ready"
        assert unrelated_task is not None and unrelated_task.status == "blocked"


def test_dependency_watcher_backfill_indexes_only_canonical_legacy_gates(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        parent = kb.create_task(conn, title="parent")
        valid = _running(conn, "valid waiter")
        kb.block_task(
            conn, valid, reason="wait", kind="dependency",
            wait_for=[_wait(parent, required_status="done")],
        )
        malformed = kb.create_task(conn, title="malformed", initial_status="blocked")
        conn.execute("DELETE FROM dependency_wait_watchers")
        conn.execute(
            "UPDATE tasks SET gate_type='dependency', gate_payload=? WHERE id=?",
            ('{"wait_for":[{"task_id":"bad"}]}', malformed),
        )

    kb.init_db()

    with kb.connect_closing() as conn:
        rows = conn.execute(
            "SELECT upstream_task_id, waiter_task_id FROM dependency_wait_watchers"
        ).fetchall()
        assert [(row["upstream_task_id"], row["waiter_task_id"]) for row in rows] == [
            (parent, valid)
        ]


def test_hard_delete_paths_remove_dependency_watcher_routes(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        archived_parent = kb.create_task(conn, title="archived upstream")
        first_waiter = _running(conn, "first waiter")
        kb.block_task(
            conn,
            first_waiter,
            reason="wait",
            kind="dependency",
            wait_for=[_wait(archived_parent, required_status="done")],
        )
        assert kb.archive_task(conn, archived_parent)
        assert not kb.delete_archived_task(conn, archived_parent)
        assert kb.get_task(conn, archived_parent) is not None
        assert conn.execute(
            "SELECT 1 FROM dependency_wait_watchers WHERE upstream_task_id = ?",
            (archived_parent,),
        ).fetchone() is not None

        second_parent = kb.create_task(conn, title="second upstream")
        deleted_waiter = _running(conn, "deleted waiter")
        kb.block_task(
            conn,
            deleted_waiter,
            reason="wait",
            kind="dependency",
            wait_for=[_wait(second_parent, required_status="done")],
        )
        assert kb.delete_task(conn, deleted_waiter)
        assert conn.execute(
            "SELECT 1 FROM dependency_wait_watchers WHERE waiter_task_id = ?",
            (deleted_waiter,),
        ).fetchone() is None


def test_delete_active_watched_upstream_is_rejected_without_stranding_waiter(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        upstream = kb.create_task(conn, title="watched upstream")
        waiter = _running(conn, "waiter")
        kb.block_task(
            conn, waiter, reason="wait", kind="dependency",
            wait_for=[_wait(upstream, required_status="done")],
        )

        assert not kb.delete_task(conn, upstream)

        assert kb.get_task(conn, upstream) is not None
        blocked = kb.get_task(conn, waiter)
        assert blocked is not None and blocked.status == "blocked"
        assert conn.execute(
            "SELECT 1 FROM dependency_wait_watchers "
            "WHERE upstream_task_id = ? AND waiter_task_id = ?",
            (upstream, waiter),
        ).fetchone() is not None



def test_delete_structural_parent_of_dependency_gate_is_rejected(
    kanban_home: Path,
) -> None:
    with kb.connect_closing() as conn:
        watched = kb.create_task(conn, title="watched")
        structural = kb.create_task(conn, title="structural")
        waiter = _running(conn, "waiter")
        kb.link_tasks(conn, structural, waiter)
        kb.block_task(
            conn, waiter, reason="wait", kind="dependency",
            wait_for=[_wait(watched, required_status="done")],
        )

        assert not kb.delete_task(conn, structural)
        assert kb.get_task(conn, structural) is not None
        blocked = kb.get_task(conn, waiter)
        assert blocked is not None and blocked.status == "blocked"


def test_archiving_waiter_clears_gate_and_reverse_routes(kanban_home: Path) -> None:
    with kb.connect_closing() as conn:
        upstream = kb.create_task(conn, title="upstream")
        waiter = _running(conn, "waiter")
        kb.block_task(
            conn, waiter, reason="wait", kind="dependency",
            wait_for=[_wait(upstream, required_status="done")],
        )

        assert kb.archive_task(conn, waiter)

        archived = kb.get_task(conn, waiter)
        assert archived is not None and archived.status == "archived"
        assert archived.gate_type is None and archived.gate_payload is None
        assert conn.execute(
            "SELECT 1 FROM dependency_wait_watchers WHERE waiter_task_id = ?",
            (waiter,),
        ).fetchone() is None
