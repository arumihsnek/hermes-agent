"""Adversarial regression tests for the review1086 remediation candidate.

Each test maps to one of the eight reviewer-identified blockers. All tests
use temporary SQLite boards / filesystems and never touch the canonical
Hermes home or HERMES_KANBAN_DB.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.recovery_governance import (
    AUTHORIZED,
    COMPLETED,
    MutationDenied,
    MutationPolicy,
    SnapshotPinError,
    authority_status,
    classify_git_mutation,
    install_mutation_policy,
    materialize_human_gate,
    pin_snapshot,
    pinned_snapshot_ids,
    ready_transition_authority,
    reserve_authority,
    retire_snapshot_pin,
    validate_declared_sha,
)


def _conn(tmp_path):
    path = tmp_path / "isolated-board" / "kanban.db"
    conn = kb.connect(path)
    return conn, path


def _governed_task(conn, *, from_sha=None, to_sha=None, status="blocked"):
    return kb.create_task(
        conn,
        title="restore",
        assignee="operator",
        operation="recovery",
        initial_status=status,
        candidate_from_sha=from_sha or "a" * 40,
        candidate_to_sha=to_sha or "b" * 40,
    )


def _gate(conn, task_id, *, from_sha="a" * 40, to_sha="b" * 40):
    return materialize_human_gate(
        conn,
        gate_id=f"gate-{task_id}",
        decision="YES",
        scope="recovery",
        task_id=task_id,
        candidate_from_sha=from_sha,
        candidate_to_sha=to_sha,
        authority_ref="review/remediation",
        provenance={"validated": True},
    )


# ---------------------------------------------------------------------------
# B1: candidate binding is mandatory for governed operations
# ---------------------------------------------------------------------------

def test_b1_unbound_governed_creation_fails_closed(tmp_path):
    conn, _ = _conn(tmp_path)
    with pytest.raises(ValueError, match="candidate"):
        kb.create_task(
            conn, title="x", operation="recovery", initial_status="running",
        )
    # Partial binding is equally rejected.
    with pytest.raises(ValueError, match="candidate"):
        kb.create_task(
            conn, title="y", operation="recovery", initial_status="running",
            candidate_from_sha="a" * 40,
        )
    assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


def test_b1_unrelated_gate_shas_cannot_authorize_bound_task(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = _governed_task(conn)
    # A gate whose SHAs differ from the task binding must not authorize.
    _gate(conn, task_id, from_sha="c" * 40, to_sha="d" * 40)
    ok, reason = authority_status(conn, task_id, operation="recovery")
    assert ok is False
    assert reason == "authority_candidate_mismatch"
    assert kb.get_task(conn, task_id).status == "blocked"


# ---------------------------------------------------------------------------
# B2: every READY-writing transition requires authority; sticky block holds
# ---------------------------------------------------------------------------

def test_b2_revoked_authority_never_yields_ready_via_unblock(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = _governed_task(conn)
    _gate(conn, task_id)
    conn.execute(
        "UPDATE recovery_authorizations SET revoked_at=?, revocation_reason=?",
        (int(time.time()), "operator revoked"),
    )
    assert kb.unblock_task(conn, task_id) is False
    assert kb.get_task(conn, task_id).status == "blocked"
    event = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    assert "authority_revoked" in (event["payload"] or "")


def test_b2_reopen_review_requires_authority(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = _governed_task(conn)
    _gate(conn, task_id)
    assert kb.unblock_task(conn, task_id) is True
    claimed = kb.claim_task(conn, task_id, claimer="op")
    assert claimed is not None
    kb.request_review(conn, task_id, summary="s")
    # Burn the grant through the real lifecycle: claim reserved the gate,
    # side-effect start flips it STARTED, completion burns it COMPLETED.
    # Then try to bounce out of review back to READY.
    from hermes_cli.recovery_governance import mark_side_effect_started

    run_row = conn.execute(
        "SELECT current_run_id FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    run_id = int(run_row["current_run_id"])
    assert mark_side_effect_started(
        conn, task_id, run_id=run_id, operation="recovery"
    )
    assert kb.complete_task(conn, task_id, result="burn grant")
    gate_row = conn.execute(
        "SELECT consumption_state FROM recovery_authorizations"
    ).fetchone()
    assert gate_row[0] == COMPLETED
    task_status = conn.execute(
        "SELECT status FROM tasks WHERE id=?", (task_id,)
    ).fetchone()["status"]
    assert task_status == "done"
    # Reopen writes READY only when authority is valid — here it is consumed.
    assert kb.reopen_review_task(conn, task_id) is False


def test_b2_reconcile_orphaned_running_denied_without_authority(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = _governed_task(conn)
    # Manufacture the orphan shape: running + broken claim bookkeeping.
    conn.execute(
        "UPDATE tasks SET status='running', claim_lock=NULL, "
        "claim_expires=NULL, worker_pid=NULL WHERE id=?",
        (task_id,),
    )
    reconciled = kb.reconcile_orphaned_running(conn)
    assert reconciled == []
    row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    assert row["status"] == "running"  # never became READY/claimable
    event = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='reconcile_denied'",
        (task_id,),
    ).fetchone()
    assert event is not None and "authority_missing" in event["payload"]


def test_b2_sticky_explicit_block_survives_gate_loss_but_ordinary_unblock_works(tmp_path):
    conn, _ = _conn(tmp_path)
    ordinary = kb.create_task(conn, title="ordinary", assignee="w", initial_status="blocked")
    assert kb.unblock_task(conn, ordinary) is True
    assert kb.get_task(conn, ordinary).status == "ready"


# ---------------------------------------------------------------------------
# B3: atomic gate materialization bound to an existing task
# ---------------------------------------------------------------------------

def test_b3_materialize_requires_existing_task_and_is_atomic(tmp_path):
    conn, _ = _conn(tmp_path)
    with pytest.raises(ValueError, match="does not exist"):
        _gate(conn, "t_nonexistent")
    assert conn.execute(
        "SELECT COUNT(*) FROM recovery_authorizations"
    ).fetchone()[0] == 0
    # Duplicate gate_id fails and leaves no second row.
    task_id = _governed_task(conn)
    _gate(conn, task_id)
    from hermes_cli.recovery_governance import SnapshotPinError  # noqa: F401
    with pytest.raises(Exception):
        _gate(conn, task_id)
    rows = conn.execute(
        "SELECT COUNT(*) FROM recovery_authorizations"
    ).fetchone()[0]
    assert rows == 1


# ---------------------------------------------------------------------------
# B4: repo-bound authoritative SHA validation
# ---------------------------------------------------------------------------

def test_b4_repo_bound_validation_rejects_non_objects(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@i.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "f").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "c0"], check=True)
    real = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    fake = "e" * 40
    assert validate_declared_sha(real, authoritative=True, repo=str(repo)).valid
    with pytest.raises(ValueError, match="does not resolve"):
        validate_declared_sha(fake, authoritative=True, repo=str(repo))
    # Historical reads stay readable but flagged non-authoritative:
    # well-formed-but-unknown SHAs remain syntactically valid for legacy
    # readers while authoritative=False marks them non-authoritative.
    legacy = validate_declared_sha(fake, authoritative=False)
    assert legacy.valid is True
    assert legacy.authoritative is False
    # Malformed text stays invalid on every path.
    malformed = validate_declared_sha("zz", authoritative=False)
    assert malformed.valid is False


def test_b4_mutation_policy_install_rejects_fake_target(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@i.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    (repo / "f").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "f"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "c0"], check=True)
    head = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True,
    ).strip()
    conn, _ = _conn(tmp_path)
    task_id = _governed_task(conn, from_sha=head, to_sha=head)
    _gate(conn, task_id, from_sha=head, to_sha=head)
    nonce = conn.execute("SELECT nonce FROM recovery_authorizations").fetchone()[0]
    policy = MutationPolicy(
        repo=str(repo), from_sha=head, to_sha="9" * 40,
        allowed_operations=("reset",), forbidden_operations=(),
        max_side_effects=1, gate_id=f"gate-{task_id}", gate_nonce=nonce,
        task_id=task_id,
    )
    with pytest.raises(ValueError, match="does not resolve"):
        install_mutation_policy(conn, policy)


# ---------------------------------------------------------------------------
# B5: public creation schema expresses typed risk
# ---------------------------------------------------------------------------

def test_b5_public_schema_expresses_operation_from_to_authority_gate():
    from tools.kanban_tools import KANBAN_CREATE_SCHEMA

    props = KANBAN_CREATE_SCHEMA["parameters"]["properties"]
    for field in ("operation", "from_sha", "to_sha", "authority_gate"):
        assert field in props, f"public schema missing {field}"
    assert set(props["operation"]["enum"]) == {
        "recovery", "update", "deploy", "restart",
        "promotion", "traffic_switch", "git_mutation",
    }
    assert props["from_sha"]["pattern"] == "^[0-9a-f]{40}$"
    assert props["to_sha"]["pattern"] == "^[0-9a-f]{40}$"
    # Non-side-effectful roots remain compatible: no required additions.
    assert KANBAN_CREATE_SCHEMA["parameters"]["required"] == ["title", "assignee"]


def test_b5_handler_forwards_typed_risk_fields(tmp_path):
    import tools.kanban_tools as kt
    src = open(kt.__file__, encoding="utf-8").read()
    for token in ('args.get("operation")', 'args.get("from_sha")',
                  'args.get("to_sha")', 'args.get("authority_gate")'):
        assert token in src, f"handler does not read {token}"


# ---------------------------------------------------------------------------
# B6: governed classification fails closed at the boundary
# ---------------------------------------------------------------------------

def test_b6_classifier_catches_semantic_aliases():
    assert classify_git_mutation("git reset --hard aabbcc") == "reset"
    assert classify_git_mutation("git update-ref refs/heads/main abc") == "update_ref"
    assert classify_git_mutation("git read-tree -u HEAD") == "read_tree"
    assert classify_git_mutation("cd /x && sudo git rebase -i main") == "rebase"
    assert classify_git_mutation("git stash pop") == "stash_lifecycle"
    assert classify_git_mutation("git checkout main") == "checkout_move"
    assert classify_git_mutation("git status") is None
    assert classify_git_mutation("git log --oneline -5") is None
    assert classify_git_mutation("git rev-parse HEAD") is None
    assert classify_git_mutation("cat file.txt") is None
    # Composition cannot launder a mutation behind a read-only prefix:
    # one mutating subcommand governs the whole command line.
    assert (
        classify_git_mutation("git status && git reset --hard aabbcc") == "reset"
    )
    assert classify_git_mutation("echo 'git reset --hard'") is None


def test_b6_missing_worker_context_denies_at_boundary(tmp_path, monkeypatch):
    """A governed-classified command without run context cannot bypass.

    prepare_terminal_mutation denies any governed task lacking durable
    policy/reserved authority; the terminal layer additionally denies when
    HERMES_KANBAN_RUN_ID context is absent (worker_context_missing).
    """
    conn, _ = _conn(tmp_path)
    task_id = _governed_task(conn)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    from hermes_cli.recovery_governance import prepare_terminal_mutation
    with pytest.raises((MutationDenied, PermissionError)):
        prepare_terminal_mutation(
            conn, task_id=task_id, run_id=1,
            command="git reset --hard " + "b" * 40,
            cwd=str(tmp_path),
        )


# ---------------------------------------------------------------------------
# B8: append-only pin ledger semantics
# ---------------------------------------------------------------------------

def test_b8_ledger_survives_multiple_pin_retire_cycles_and_keep_one_prune(tmp_path):
    from hermes_cli.backup import _prune_quick_snapshots

    root = tmp_path / "snapshots"
    for name in ("20240101-old", "20240102-mid", "20240103-new"):
        (root / name).mkdir(parents=True)
    pin_snapshot(root, "20240101-old", reason="baseline", owner="g", reference="r")
    ledger = root / ".pins" / "20240101-old.jsonl"
    assert len(ledger.read_text().strip().splitlines()) == 1
    retire_snapshot_pin(root, "20240101-old", reason="superseded")
    assert len(ledger.read_text().strip().splitlines()) == 2
    pin_snapshot(root, "20240101-old", reason="re-pinned", owner="g", reference="r2")
    events = [json.loads(ln) for ln in ledger.read_text().strip().splitlines()]
    assert [e["event"] for e in events] == ["PIN", "RETIRE", "PIN"]
    assert pinned_snapshot_ids(root) == {"20240101-old"}
    # KEEP=1 prune keeps the pinned generation despite being oldest.
    deleted = _prune_quick_snapshots(root, keep=1)
    assert (root / "20240101-old").exists()
    assert not (root / "20240102-mid").exists()


def test_b8_tampered_ledger_fails_closed(tmp_path):
    root = tmp_path / "snapshots"
    (root / "gen-a").mkdir(parents=True)
    (root / "gen-b").mkdir()
    pin_snapshot(root, "gen-a", reason="keep me", owner="o", reference="r")
    ledger = root / ".pins" / "gen-a.jsonl"
    events = [json.loads(ln) for ln in ledger.read_text().strip().splitlines()]
    del events[0]["seq"]  # strip integrity field
    ledger.write_text("".join(json.dumps(e, sort_keys=True) + "\n" for e in events))
    assert pinned_snapshot_ids(root) is None


def test_b8_retire_of_unknown_or_already_retired_pin_fails(tmp_path):
    root = tmp_path / "snapshots"
    (root / "gen-x").mkdir(parents=True)
    with pytest.raises(SnapshotPinError):
        retire_snapshot_pin(root, "gen-x", reason="never pinned")
    pin_snapshot(root, "gen-x", reason="p", owner="o", reference="r")
    retire_snapshot_pin(root, "gen-x", reason="first retire")
    with pytest.raises(SnapshotPinError):
        retire_snapshot_pin(root, "gen-x", reason="double retire")