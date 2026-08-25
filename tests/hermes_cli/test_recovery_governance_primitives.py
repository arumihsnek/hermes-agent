"""Adversarial tests for the recovery governance candidate.

All tests use a temporary SQLite board and filesystem.  They deliberately do
not use HERMES_KANBAN_DB or the canonical Hermes home.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.recovery_governance import (
    AUTHORIZED,
    SIDE_EFFECT_RESERVED,
    SIDE_EFFECT_STARTED,
    COMPLETED,
    SnapshotPinError,
    authority_status,
    complete_side_effect,
    ensure_governance_schema,
    materialize_human_gate,
    mark_side_effect_started,
    pin_snapshot,
    pinned_snapshot_ids,
    retire_snapshot_pin,
    reserve_authority,
    MutationPolicy,
    classify_git_mutation,
    install_mutation_policy,
    prepare_terminal_mutation,
    validate_declared_sha,
    validate_run_metadata,
)


def _conn(tmp_path):
    path = tmp_path / "isolated-board" / "kanban.db"
    conn = kb.connect(path)
    ensure_governance_schema(conn)
    return conn, path


def _gate(conn, task_id, *, from_sha="a" * 40, to_sha="b" * 40, expires_at=None):
    return materialize_human_gate(
        conn,
        gate_id=f"gate-{task_id}",
        decision="YES",
        scope="recovery",
        task_id=task_id,
        candidate_from_sha=from_sha,
        candidate_to_sha=to_sha,
        authority_ref="review/run-1",
        expires_at=expires_at,
        provenance={"human_comment_id": 123, "validated": True},
    )


def test_recovery_without_gate_cannot_be_ready_or_claimed(tmp_path):
    conn, _ = _conn(tmp_path)
    # Blocker B1/B5 remediation: creating a side-effectful task WITHOUT its
    # candidate binding now fails closed at the creation boundary itself.
    with pytest.raises(ValueError, match="candidate_from_sha"):
        kb.create_task(
            conn, title="restore", assignee="operator", created_by="coder",
            operation="recovery", initial_status="running",
        )
    assert conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE title='restore'"
    ).fetchone()[0] == 0
    # A bound governed task without any materialized gate stays blocked,
    # cannot promote via recompute, and cannot be claimed.
    task_id = kb.create_task(
        conn, title="restore", assignee="operator", created_by="coder",
        operation="recovery", initial_status="running",
        candidate_from_sha="a" * 40, candidate_to_sha="b" * 40,
    )
    task = kb.get_task(conn, task_id)
    assert task.status == "blocked"
    assert kb.recompute_ready(conn) == 0
    assert kb.claim_task(conn, task_id, claimer="worker") is None
    event = conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    assert "authority_missing" in (event["payload"] or "")


def test_gate_candidate_scope_expiry_and_revocation_are_fail_closed(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = kb.create_task(
        conn, title="restore", assignee="operator", created_by="operator",
        operation="recovery", initial_status="blocked",
        candidate_from_sha="a" * 40, candidate_to_sha="b" * 40,
    )
    assert _gate(conn, task_id)
    assert authority_status(conn, task_id, operation="recovery", from_sha="a" * 40, to_sha="b" * 40) == (True, None)
    assert authority_status(conn, task_id, operation="recovery", from_sha="a" * 40, to_sha="c" * 40)[1] == "authority_candidate_mismatch"
    conn.execute("UPDATE recovery_authorizations SET expires_at=? WHERE gate_id=?", (int(time.time()) - 1, f"gate-{task_id}"))
    assert authority_status(conn, task_id, operation="recovery")[1] == "authority_expired"
    conn.execute("UPDATE recovery_authorizations SET expires_at=NULL, revoked_at=?, revocation_reason=? WHERE gate_id=?", (int(time.time()), "test", f"gate-{task_id}"))
    assert authority_status(conn, task_id, operation="recovery")[1] == "authority_revoked"


def test_authority_consumption_is_atomic_and_burns_after_started(tmp_path):
    conn, path = _conn(tmp_path)
    task_id = kb.create_task(
        conn, title="restore", assignee="operator", created_by="operator",
        operation="recovery", initial_status="blocked",
        candidate_from_sha="a" * 40, candidate_to_sha="b" * 40,
    )
    _gate(conn, task_id)
    # A gate is only reserved once, even through two independent connections.
    results = []
    barrier = threading.Barrier(2)

    def reserve():
        c = kb.connect(path)
        barrier.wait()
        results.append(reserve_authority(c, task_id, run_id=7))

    t1 = threading.Thread(target=reserve)
    t2 = threading.Thread(target=reserve)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sorted(results) == [False, True]
    row = conn.execute("SELECT consumption_state FROM recovery_authorizations").fetchone()
    assert row[0] == SIDE_EFFECT_RESERVED
    assert mark_side_effect_started(conn, task_id, run_id=7, operation="reset") is True
    assert conn.execute("SELECT consumption_state FROM recovery_authorizations").fetchone()[0] == SIDE_EFFECT_STARTED
    assert complete_side_effect(conn, task_id, run_id=7, outcome="failed_after_side_effect") is True
    assert conn.execute("SELECT consumption_state FROM recovery_authorizations").fetchone()[0] == COMPLETED
    assert reserve_authority(conn, task_id, run_id=8) is False


def test_claim_boundary_reserves_governed_task_and_binds_run(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = kb.create_task(
        conn, title="restore", assignee="operator", operation="recovery",
        initial_status="blocked", candidate_from_sha="a" * 40,
        candidate_to_sha="b" * 40,
    )
    _gate(conn, task_id)
    assert kb.unblock_task(conn, task_id) is True
    claimed = kb.claim_task(conn, task_id, claimer="operator")
    assert claimed is not None
    auth = conn.execute(
        "SELECT consumption_state FROM recovery_authorizations WHERE task_id=?", (task_id,)
    ).fetchone()
    effect = conn.execute(
        "SELECT run_id, state FROM recovery_side_effects WHERE task_id=?", (task_id,)
    ).fetchone()
    assert auth[0] == SIDE_EFFECT_RESERVED
    assert effect["run_id"] == claimed.current_run_id
    assert effect["state"] == SIDE_EFFECT_RESERVED


def test_real_terminal_preflight_uses_durable_policy_for_git_aliases(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    (repo / "file").write_text("baseline\n")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "baseline"], check=True)
    # Blocker B4 remediation: every declared SHA below must be a real Git
    # object in the bound repo — arbitrary 40-hex strings are rejected.
    (repo / "file").write_text("rollback-target\n")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "target"], check=True)
    to_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "file").write_text("current-head\n")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "head"], check=True)
    from_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    conn, _ = _conn(tmp_path)
    task_id = kb.create_task(conn, title="restore", operation="recovery", initial_status="blocked",
                   candidate_from_sha=from_sha, candidate_to_sha=to_sha)
    _gate(conn, task_id, from_sha=from_sha, to_sha=to_sha)
    nonce = conn.execute("SELECT nonce FROM recovery_authorizations").fetchone()[0]
    install_mutation_policy(conn, MutationPolicy(
        repo=str(repo), from_sha=from_sha, to_sha=to_sha,
        allowed_operations=("reset",), forbidden_operations=("read_tree", "update_ref"),
        max_side_effects=1, gate_id=f"gate-{task_id}", gate_nonce=nonce, task_id=task_id,
    ))
    assert kb.unblock_task(conn, task_id) is True
    claimed = kb.claim_task(conn, task_id, claimer="operator")
    assert claimed is not None
    assert classify_git_mutation("git read-tree -u " + to_sha) == "read_tree"
    with pytest.raises(PermissionError):
        prepare_terminal_mutation(
            conn, task_id=task_id, run_id=claimed.current_run_id,
            command="git read-tree -u " + to_sha, cwd=str(repo),
        )
    assert prepare_terminal_mutation(
        conn, task_id=task_id, run_id=claimed.current_run_id,
        command="git reset --hard " + to_sha, cwd=str(repo),
    ) == "reset"
    assert conn.execute("SELECT consumption_state FROM recovery_authorizations").fetchone()[0] == SIDE_EFFECT_STARTED


def test_structured_policy_blocks_equivalent_git_bypasses():
    from hermes_cli.recovery_governance import MutationPolicy, enforce_mutation

    policy = MutationPolicy(
        repo="/repo", from_sha="a" * 40, to_sha="b" * 40,
        allowed_operations=("move_ref",),
        forbidden_operations=("rewrite_worktree", "reset", "read_tree", "update_ref"),
        max_side_effects=1, gate_id="g", gate_nonce="n", task_id="t",
    )
    with pytest.raises(PermissionError):
        enforce_mutation(policy, operation="read_tree", repo="/repo", from_sha="a" * 40, to_sha="b" * 40)
    with pytest.raises(PermissionError):
        enforce_mutation(policy, operation="update_ref", repo="/repo", from_sha="a" * 40, to_sha="b" * 40)
    enforce_mutation(policy, operation="move_ref", repo="/repo", from_sha="a" * 40, to_sha="b" * 40)


def test_guarded_mutation_marks_started_before_callback_and_burns_on_crash(tmp_path):
    from hermes_cli.recovery_governance import execute_guarded_mutation, MutationPolicy
    conn, _ = _conn(tmp_path)
    task_id = kb.create_task(conn, title="restore", operation="recovery", initial_status="blocked",
                   candidate_from_sha="a" * 40, candidate_to_sha="b" * 40)
    _gate(conn, task_id)
    assert reserve_authority(conn, task_id, run_id=9) is True
    policy = MutationPolicy(
        repo="/repo", from_sha="a" * 40, to_sha="b" * 40,
        allowed_operations=("reset",), forbidden_operations=(), max_side_effects=1,
        gate_id=f"gate-{task_id}", gate_nonce=conn.execute("SELECT nonce FROM recovery_authorizations").fetchone()[0],
        task_id=task_id,
    )
    with pytest.raises(RuntimeError):
        execute_guarded_mutation(
            conn, task_id=task_id, run_id=9, policy=policy, operation="reset",
            repo="/repo", from_sha="a" * 40, to_sha="b" * 40,
            effect=lambda: (_ for _ in ()).throw(RuntimeError("crash")),
        )
    assert conn.execute("SELECT consumption_state FROM recovery_authorizations").fetchone()[0] == COMPLETED
    assert reserve_authority(conn, task_id, run_id=10) is False


def test_explicit_block_is_sticky_but_dependency_block_recovers(tmp_path):
    conn, _ = _conn(tmp_path)
    explicit = kb.create_task(conn, title="hold", assignee="worker", initial_status="blocked")
    assert kb.recompute_ready(conn) == 0
    assert kb.recompute_ready(conn) == 0
    assert kb.get_task(conn, explicit).status == "blocked"
    assert kb.unblock_task(conn, explicit) is True
    assert kb.get_task(conn, explicit).status == "ready"

    parent = kb.create_task(conn, title="parent", assignee="worker")
    child = kb.create_task(conn, title="child", assignee="worker", parents=[parent])
    assert kb.get_task(conn, child).status == "todo"
    assert kb.block_task(conn, child, kind="dependency", reason="wait") is True
    conn.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert kb.recompute_ready(conn) == 1
    assert kb.get_task(conn, child).status == "ready"


def test_legacy_rows_and_legitimate_root_tasks_remain_usable(tmp_path):
    conn, _ = _conn(tmp_path)
    root = kb.create_task(conn, title="ordinary root", assignee="worker")
    assert kb.get_task(conn, root).status == "ready"
    conn.execute(
        "INSERT INTO tasks(id,title,status,created_at,workspace_kind,created_by) "
        "VALUES('t_64d182d4','historical restore','done',1,'scratch','coder')"
    )
    historical = kb.get_task(conn, "t_64d182d4")
    assert historical is not None
    assert historical.authority_gate_id is None
    assert authority_status(conn, "t_64d182d4", operation="recovery")[1] == "authority_missing"


def test_revoked_unused_gate_cannot_be_reserved(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = kb.create_task(conn, title="revoked", operation="recovery", initial_status="blocked",
                   candidate_from_sha="a" * 40, candidate_to_sha="b" * 40)
    _gate(conn, task_id)
    conn.execute(
        "UPDATE recovery_authorizations SET revoked_at=?, revocation_reason=?",
        (int(time.time()), "operator revoked"),
    )
    assert reserve_authority(conn, task_id, run_id=1) is False


def test_snapshot_pin_is_append_only_and_safe(tmp_path):
    root = tmp_path / "snapshots"
    old = root / "old"
    new = root / "new"
    old.mkdir(parents=True)
    new.mkdir()
    pin_snapshot(root, "old", reason="rollback_baseline", owner="recovery", reference="gate-1", manifest_hash="h")
    assert pinned_snapshot_ids(root) == {"old"}
    retire_snapshot_pin(root, "old", reason="replacement accepted")
    assert pinned_snapshot_ids(root) == set()
    with pytest.raises(SnapshotPinError):
        pin_snapshot(root, "../escape", reason="bad", owner="x", reference="y")
    # Re-pin after retirement appends a NEW event; the ledger keeps history
    # and the pin becomes active again without rewriting prior lines.
    ledger = root / ".pins" / "old.jsonl"
    retired_lines = len(ledger.read_text().strip().splitlines())
    pin_snapshot(root, "old", reason="re-pinned", owner="recovery", reference="gate-2")
    lines = ledger.read_text().strip().splitlines()
    assert len(lines) == retired_lines + 1
    assert pinned_snapshot_ids(root) == {"old"}
    import json as _json
    events = [_json.loads(ln) for ln in lines]
    assert [e["event"] for e in events] == ["PIN", "RETIRE", "PIN"]
    # Retirement is explicit and separately recorded: retiring the re-pinned
    # pin succeeds (it is active), but a THIRD event cannot retire an already
    # retired tip.
    retire_snapshot_pin(root, "old", reason="retired again")
    with pytest.raises(SnapshotPinError):
        retire_snapshot_pin(root, "old", reason="double retire")
    lines = ledger.read_text().strip().splitlines()
    events = [_json.loads(ln) for ln in lines]
    assert [e["event"] for e in events] == ["PIN", "RETIRE", "PIN", "RETIRE"]
    assert pinned_snapshot_ids(root) == set()
    # Tampering with a ledger line (seq gap) fails closed.
    tampered = [_json.loads(ln) for ln in lines]
    del tampered[1]
    ledger.write_text("".join(_json.dumps(e, sort_keys=True) + "\n" for e in tampered))
    assert pinned_snapshot_ids(root) is None
    # A malformed foreign ledger file also stops the world (prune must not run).
    (root / ".pins" / "broken.jsonl").write_text("not-json")
    assert pinned_snapshot_ids(root) is None


def test_keep_one_prune_preserves_pinned_old_generation(tmp_path):
    from hermes_cli.backup import _prune_quick_snapshots

    root = tmp_path / "snapshots"
    for name in ("20240101-old", "20240102-middle", "20240103-new"):
        (root / name).mkdir(parents=True)
    pin_snapshot(root, "20240101-old", reason="rollback_baseline", owner="gate", reference="g")
    assert _prune_quick_snapshots(root, keep=1) == 1
    assert (root / "20240101-old").exists()
    assert (root / "20240103-new").exists()
    assert not (root / "20240102-middle").exists()
    retire_snapshot_pin(root, "20240101-old", reason="retired")
    (root / "20240104-latest").mkdir()
    assert _prune_quick_snapshots(root, keep=1) == 2
    assert not (root / "20240101-old").exists()


def test_sha_validation_flags_historical_but_rejects_authoritative():
    assert validate_declared_sha("a" * 39, authoritative=False).valid is False
    with pytest.raises(ValueError):
        validate_declared_sha("a" * 39, authoritative=True)
    assert validate_declared_sha("a" * 40, authoritative=True).valid is True
    legacy = validate_run_metadata({"head_after": "a" * 39}, authoritative=False)
    assert "head_after:malformed_or_truncated_sha" in legacy["_governance_flags"]
    with pytest.raises(ValueError):
        validate_run_metadata({"head_after": "a" * 39}, authoritative=True)


def test_comment_yes_is_not_authority_without_validated_materialization(tmp_path):
    conn, _ = _conn(tmp_path)
    task_id = kb.create_task(conn, title="historical restore", operation="recovery", initial_status="blocked",
                   candidate_from_sha="a" * 40, candidate_to_sha="b" * 40)
    with pytest.raises(ValueError, match="validated"):
        materialize_human_gate(
            conn, gate_id="comment-only", decision="YES", scope="recovery",
            task_id=task_id, candidate_from_sha="a" * 40, candidate_to_sha="b" * 40,
            authority_ref="comment/yes", provenance={"comment": "YES"},
        )
    assert conn.execute("SELECT COUNT(*) FROM recovery_authorizations").fetchone()[0] == 0
