"""Concurrency + provenance tests for the canonical Kanban mutation primitives.

Live incidents driving these contracts (hermes-chatgpt-mcp, 2026-08-22):
  * a superseded card was re-claimed by the dispatcher ticker mid-flight and
    spawned an UNAUTHORIZED switch worker (run 979);
  * reconciliations had been done via raw SQLite because no command path
    exposed supersede/reparent.

Contract under test:
  * claim_task must LOSE every race against supersede/reparent/archive:
    a card being superseded/reparented/archived can never be claimed;
  * supersede_task refuses to strand a RUNNING worker unless the caller
    pins the exact live run id (expected_run_id);
  * supersede is idempotent toward the same successor only;
  * reparent retires ALL old edges by default, carries typed gates,
    refuses cycles/terminal states, and demotes wrongly-ready children.
"""

import json
from pathlib import Path

import pytest

import hermes_cli.kanban_db as kb


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _task(conn, title, **kw):
    return kb.create_task(conn, title=title, assignee="worker", **kw)


# ---------------------------------------------------------------------------
# supersede vs claim races
# ---------------------------------------------------------------------------


def test_cannot_claim_card_superseded_in_same_txn(board):
    with kb.connect() as conn:
        parent = _task(conn, "p")
        kid = kb.create_task(conn, title="k", assignee="worker", parents=[parent])
        assert kb.supersede_task(conn, kid, _task(conn, "replacement"))
        # card is now 'superseded' — the dispatcher's claim must refuse.
        assert kb.claim_task(conn, kid) is None
        row = dict(conn.execute("SELECT status FROM tasks WHERE id=?", (kid,)).fetchone())
        assert row["status"] == "superseded"


def test_supersede_running_task_without_pin_is_refused(board):
    with kb.connect() as conn:
        tid = _task(conn, "running victim")
        claimed = kb.claim_task(conn, tid)
        assert claimed is not None and claimed.status == "running"
        # No pin -> refusal; the live worker must NOT be yanked.
        assert kb.supersede_task(conn, tid, _task(conn, "succ")) is False
        row = dict(conn.execute("SELECT status, current_run_id FROM tasks WHERE id=?", (tid,)).fetchone())
        assert row["status"] == "running"
        # Wrong pin -> also refused.
        assert kb.supersede_task(conn, tid, _task(conn, "succ2"), expected_run_id=999999) is False
        assert dict(conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone())["status"] == "running"


def test_supersede_running_with_exact_pin_closes_run_and_writes_provenance(board):
    with kb.connect() as conn:
        tid = _task(conn, "victim")
        claimed = kb.claim_task(conn, tid)
        run_id = int(claimed.current_run_id)
        succ = _task(conn, "successor")
        assert kb.supersede_task(conn, tid, succ, actor="controller",
                                 reason="generation reconciliation",
                                 expected_run_id=run_id) is True
        row = dict(conn.execute("SELECT status, superseded_by, current_run_id, claim_lock, worker_pid FROM tasks WHERE id=?", (tid,)).fetchone())
        assert row["status"] == "superseded" and row["superseded_by"] == succ
        assert row["current_run_id"] is None and row["claim_lock"] is None
        run = dict(conn.execute("SELECT status, outcome FROM task_runs WHERE id=?", (run_id,)).fetchone())
        assert run["status"] == "superseded" and run["outcome"] == "superseded"
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (tid,))]
        assert "superseded" in kinds
        ev = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='superseded'", (tid,)).fetchone()
        payload = json.loads(ev[0])
        assert payload["actor"] == "controller" and payload["reason"] == "generation reconciliation"


def test_supersede_idempotent_same_successor_only(board):
    with kb.connect() as conn:
        tid = _task(conn, "x")
        s1 = _task(conn, "s1")
        s2 = _task(conn, "s2")
        assert kb.supersede_task(conn, tid, s1) is True
        n_before = conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id=? AND kind='superseded'", (tid,)
        ).fetchone()[0]
        assert kb.supersede_task(conn, tid, s1) is True   # idempotent no-op
        n_after = conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id=? AND kind='superseded'", (tid,)
        ).fetchone()[0]
        assert n_before == n_after
        assert kb.supersede_task(conn, tid, s2) is False  # divergent successor refused
        assert dict(conn.execute("SELECT superseded_by FROM tasks WHERE id=?", (tid,)).fetchone())["superseded_by"] == s1


def test_supersede_refuses_done_and_archived_history(board):
    """Finished evidence is never rewritten: done cards cannot be superseded,
    and archived ones go through resolve_archived_parent() instead."""
    with kb.connect() as conn:
        done_id = _task(conn, "finished")
        kb.complete_task(conn, done_id, result="x", summary="y")
        succ = _task(conn, "succ-done")
        with pytest.raises(ValueError, match="done"):
            kb.supersede_task(conn, done_id, succ)
        assert dict(conn.execute("SELECT status FROM tasks WHERE id=?", (done_id,)).fetchone())["status"] == "done"

        arch_id = _task(conn, "archived-card")
        kb.archive_task(conn, arch_id)
        with pytest.raises(ValueError, match="resolve_archived_parent"):
            kb.supersede_task(conn, arch_id, _task(conn, "succ-arch"))
        assert dict(conn.execute("SELECT status FROM tasks WHERE id=?", (arch_id,)).fetchone())["status"] == "archived"
        # The canonical archived-history path still works.
        assert kb.resolve_archived_parent(conn, arch_id, succ) is True


# ---------------------------------------------------------------------------
# reparent semantics
# ---------------------------------------------------------------------------


def test_reparent_moves_child_and_retires_old_edges_by_default(board):
    with kb.connect() as conn:
        p1 = _task(conn, "p1")
        p2 = _task(conn, "p2")
        new = _task(conn, "newp")
        kid = kb.create_task(conn, title="kid", assignee="worker", parents=[p1, p2])
        assert kb.reparent_task(conn, kid, new) is True
        parents = [r["parent_id"] for r in conn.execute(
            "SELECT parent_id FROM task_links WHERE child_id=? AND edge_state='active'", (kid,))]
        assert parents == [new]
        retired = {r["parent_id"] for r in conn.execute(
            "SELECT parent_id FROM task_links WHERE child_id=? AND edge_state='retired'", (kid,))}
        assert retired == {p1, p2}
        kinds = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=?", (kid,))]
        assert "reparented" in kinds


def test_reparent_carries_typed_authorization_gate_and_demotes_ready(board):
    with kb.connect() as conn:
        gate_parent = _task(conn, "gate")
        kid = _task(conn, "child")  # no parents -> ready
        assert dict(conn.execute("SELECT status FROM tasks WHERE id=?", (kid,)).fetchone())["status"] == "ready"
        ok = kb.reparent_task(
            conn, kid, gate_parent,
            dependency_gate={"gate_type": "authorization",
                             "accepted_values": ["YES"],
                             "authorization_scope": "traffic_switch_once"},
        )
        assert ok is True
        gate = dict(conn.execute(
            "SELECT gate_type, accepted_values, authorization_scope FROM task_dependency_gates "
            "WHERE parent_id=? AND child_id=?", (gate_parent, kid)).fetchone())
        assert gate["gate_type"] == "authorization"
        assert json.loads(gate["accepted_values"]) == ["YES"]
        assert gate["authorization_scope"] == "traffic_switch_once"
        # wrongly-ready child must be demoted until the authorization gate passes
        assert dict(conn.execute("SELECT status FROM tasks WHERE id=?", (kid,)).fetchone())["status"] == "todo"
        el = kb.get_dispatch(conn, kid)
        assert not el.eligible


def test_get_dispatch_ignores_retired_edges(board):
    with kb.connect() as conn:
        p = _task(conn, "p")
        child = _task(conn, "c")
        s = _task(conn, "succ")
        kb.link_tasks(conn, p, child,
                      dependency_gate={"gate_type": "outcome",
                                       "accepted_values": ["PASS"]})
        # reparent to a successor retires the p->child edge
        kb.reparent_task(conn, child, s, replace_parent_id=p,
                         dependency_gate={"gate_type": "outcome",
                                          "accepted_values": ["PASS"]})
        d = kb.get_dispatch(conn, child)
        assert not d.eligible
        assert all(f.parent_id != p for f in d.failures), d.failures


def test_reparent_refuses_cycle_and_terminal_child(board):
    with kb.connect() as conn:
        p = _task(conn, "p")
        kid = kb.create_task(conn, title="k", assignee="worker", parents=[p])
        # cycle: making the parent depend on its own child
        with pytest.raises(ValueError, match="cycle"):
            kb.reparent_task(conn, p, kid)
        # terminal child cannot be moved
        done_id = _task(conn, "donor")
        kb.complete_task(conn, done_id, result="x", summary="y")
        with pytest.raises(ValueError, match="terminal"):
            kb.reparent_task(conn, done_id, kid)


# ---------------------------------------------------------------------------
# archive vs claim
# ---------------------------------------------------------------------------


def test_archived_or_blocked_card_cannot_be_claimed(board):
    with kb.connect() as conn:
        a = _task(conn, "to-archive")
        b = _task(conn, "to-block")
        kb.archive_task(conn, a)
        assert kb.claim_task(conn, a) is None
        kb.block_task(conn, b, reason="held", kind="capability")
        assert kb.claim_task(conn, b) is None
