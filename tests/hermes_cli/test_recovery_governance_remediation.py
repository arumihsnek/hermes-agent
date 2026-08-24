"""RED tests for the review-1086 governance remediation."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.recovery_governance import (
    MutationDenied,
    authority_status,
    is_side_effectful_operation,
    materialize_human_gate,
    pinned_snapshot_ids,
    pin_snapshot,
    revoke_authorization,
    retire_snapshot_pin,
    validate_declared_sha,
)


BASE = "a" * 40
TARGET = "b" * 40


def _conn(tmp_path: Path):
    return kb.connect(tmp_path / "board" / "kanban.db")


def _task(conn, *, operation="recovery", from_sha=BASE, to_sha=TARGET):
    return kb.create_task(
        conn,
        title="governed task",
        assignee="operator",
        operation=operation,
        candidate_from_sha=from_sha,
        candidate_to_sha=to_sha,
        initial_status="blocked",
    )


def _gate(conn, task_id, *, from_sha=BASE, to_sha=TARGET):
    return materialize_human_gate(
        conn,
        gate_id=f"gate-{task_id}",
        decision="YES",
        scope="recovery",
        task_id=task_id,
        candidate_from_sha=from_sha,
        candidate_to_sha=to_sha,
        authority_ref="review/run-1086",
        provenance={"validated": True, "source": "review-1086"},
    )


def test_missing_task_candidate_identity_rejects_unrelated_gate(tmp_path):
    conn = _conn(tmp_path)
    task_id = kb.create_task(
        conn, title="missing binding", operation="recovery", initial_status="blocked"
    )
    with pytest.raises(ValueError, match="candidate"):
        _gate(conn, task_id)
    assert authority_status(conn, task_id)[0] is False
    assert kb.unblock_task(conn, task_id) is False
    assert kb.get_task(conn, task_id).status == "blocked"


def test_revoked_authority_unblock_never_reaches_ready(tmp_path):
    conn = _conn(tmp_path)
    task_id = _task(conn)
    _gate(conn, task_id)
    revoke_authorization(conn, f"gate-{task_id}", reason="review revoked")
    assert kb.unblock_task(conn, task_id) is False
    assert kb.get_task(conn, task_id).status == "blocked"


def test_revoked_authority_reopen_never_reaches_ready(tmp_path):
    conn = _conn(tmp_path)
    task_id = _task(conn)
    _gate(conn, task_id)
    conn.execute(
        "UPDATE tasks SET status='review', explicit_blocked=0 WHERE id=?", (task_id,)
    )
    revoke_authorization(conn, f"gate-{task_id}", reason="review revoked")
    assert kb.reopen_review_task(conn, task_id) is False
    assert kb.get_task(conn, task_id).status == "blocked"


def test_revoked_authority_reconcile_never_reaches_ready(tmp_path):
    conn = _conn(tmp_path)
    task_id = _task(conn)
    _gate(conn, task_id)
    conn.execute(
        "UPDATE tasks SET status='running', claim_lock=NULL, claim_expires=NULL, "
        "worker_pid=NULL WHERE id=?",
        (task_id,),
    )
    revoke_authorization(conn, f"gate-{task_id}", reason="review revoked")
    assert kb.reconcile_orphaned_running(conn) == [task_id]
    assert kb.get_task(conn, task_id).status == "blocked"


def test_gate_materialization_requires_existing_task(tmp_path):
    conn = _conn(tmp_path)
    with pytest.raises(ValueError, match="task"):
        materialize_human_gate(
            conn,
            gate_id="orphan-gate",
            decision="YES",
            scope="recovery",
            task_id="t_missing",
            candidate_from_sha=BASE,
            candidate_to_sha=TARGET,
            authority_ref="review/run-1086",
            provenance={"validated": True},
        )
    assert conn.execute(
        "SELECT COUNT(*) FROM recovery_authorizations WHERE gate_id='orphan-gate'"
    ).fetchone()[0] == 0


def test_gate_binding_rolls_back_when_task_update_fails(tmp_path):
    conn = _conn(tmp_path)
    task_id = _task(conn)
    conn.execute(
        "CREATE TRIGGER fail_gate_binding AFTER UPDATE OF authority_gate_id ON tasks "
        "BEGIN SELECT RAISE(ABORT, 'forced binding failure'); END;"
    )
    with pytest.raises(Exception, match="forced binding failure"):
        _gate(conn, task_id)
    assert conn.execute(
        "SELECT COUNT(*) FROM recovery_authorizations WHERE task_id=?", (task_id,)
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT authority_gate_id FROM tasks WHERE id=?", (task_id,)
    ).fetchone()[0] is None


def test_duplicate_gate_nonce_fails_without_partial_binding(tmp_path):
    conn = _conn(tmp_path)
    first = _task(conn)
    second = _task(conn)
    materialize_human_gate(
        conn,
        gate_id="first-gate",
        decision="YES",
        scope="recovery",
        task_id=first,
        candidate_from_sha=BASE,
        candidate_to_sha=TARGET,
        authority_ref="review/run-1086",
        nonce="same-nonce",
        provenance={"validated": True},
    )
    with pytest.raises(ValueError, match="nonce"):
        materialize_human_gate(
            conn,
            gate_id="second-gate",
            decision="YES",
            scope="recovery",
            task_id=second,
            candidate_from_sha=BASE,
            candidate_to_sha=TARGET,
            authority_ref="review/run-1086",
            nonce="same-nonce",
            provenance={"validated": True},
        )
    assert conn.execute(
        "SELECT COUNT(*) FROM recovery_authorizations WHERE gate_id='second-gate'"
    ).fetchone()[0] == 0


def _git_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    (repo / "file").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"], check=True)
    first = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "file").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "two"], check=True)
    second = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, first, second


def test_authoritative_sha_requires_existing_commit_object(tmp_path):
    repo, first, second = _git_repo(tmp_path)
    assert validate_declared_sha(first, authoritative=True, repo=str(repo)).valid
    with pytest.raises(ValueError, match="object"):
        validate_declared_sha("0" * 40, authoritative=True, repo=str(repo))
    blob = subprocess.check_output(
        ["git", "-C", str(repo), "hash-object", "-w", "--stdin"],
        input=b"blob\n",
    ).decode().strip()
    with pytest.raises(ValueError, match="commit"):
        validate_declared_sha(blob, authoritative=True, repo=str(repo), expected_type="commit")
    assert validate_declared_sha(second, authoritative=True, repo=str(repo)).valid


def test_historical_bad_sha_remains_readable_and_flagged(tmp_path):
    from hermes_cli.recovery_governance import validate_run_metadata

    repo, _, _ = _git_repo(tmp_path)
    historical = validate_run_metadata(
        {"head_after": "0" * 40}, authoritative=False, repo=repo
    )
    assert "head_after:unknown_git_object" in historical["_governance_flags"]


def test_public_create_schema_roundtrips_governance_fields():
    from tools.kanban_tools import KANBAN_CREATE_SCHEMA

    properties = KANBAN_CREATE_SCHEMA["parameters"]["properties"]
    assert {"operation", "from_sha", "to_sha", "authority_gate"} <= set(properties)


def test_public_create_persists_structured_governance_metadata(tmp_path, monkeypatch):
    from tools.kanban_tools import _handle_create

    db_path = tmp_path / "public-like" / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(db_path))
    monkeypatch.setenv("HERMES_PROFILE", "coder")
    result = json.loads(_handle_create({
        "title": "public governed create",
        "assignee": "operator",
        "initial_status": "blocked",
        "operation": "recovery",
        "from_sha": BASE,
        "to_sha": TARGET,
        "authority_gate": "gate-not-yet-materialized",
    }))
    assert result["ok"] is True
    conn = kb.connect(db_path)
    task = kb.get_task(conn, result["task_id"])
    assert task.governance_operation == "recovery"
    assert task.candidate_from_sha == BASE
    assert task.candidate_to_sha == TARGET
    assert task.authority_gate_id == "gate-not-yet-materialized"
    assert task.status == "blocked"


def test_governed_terminal_mutation_without_context_is_denied(tmp_path):
    from hermes_cli.recovery_governance import prepare_terminal_mutation

    conn = _conn(tmp_path)
    with pytest.raises(MutationDenied, match="context"):
        prepare_terminal_mutation(
            conn,
            task_id=None,
            run_id=None,
            command="git reset --hard " + TARGET,
            cwd=str(tmp_path),
            env_type="local",
        )


def test_safe_git_status_and_shell_are_not_governed(tmp_path):
    from hermes_cli.recovery_governance import classify_git_mutation, prepare_terminal_mutation

    conn = _conn(tmp_path)
    assert classify_git_mutation("git status --short") is None
    assert prepare_terminal_mutation(
        conn, task_id=None, run_id=None, command="git status --short",
        cwd=str(tmp_path), env_type="local",
    ) is None
    assert classify_git_mutation("printf safe") is None


def test_non_local_governed_terminal_mutation_is_denied(tmp_path):
    from hermes_cli.recovery_governance import prepare_terminal_mutation

    conn = _conn(tmp_path)
    with pytest.raises(MutationDenied, match="non_local"):
        prepare_terminal_mutation(
            conn,
            task_id="t_missing",
            run_id=1,
            command="git reset --hard " + TARGET,
            cwd=str(tmp_path),
            env_type="docker",
        )


def test_pin_ledger_retains_history_and_prune_uses_active_state(tmp_path):
    from hermes_cli.backup import _prune_quick_snapshots

    root = tmp_path / "snapshots"
    for name in ("20240101-old", "20240102-middle", "20240103-new"):
        (root / name).mkdir(parents=True)
    pin_snapshot(root, "20240101-old", reason="rollback", owner="gate", reference="g1", manifest_hash="m1")
    pin_snapshot(root, "20240101-old", reason="renewed", owner="gate", reference="g2", manifest_hash="m2")
    assert _prune_quick_snapshots(root, keep=1) == 1
    assert (root / "20240101-old").exists()
    events = (root / ".pins" / "events.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(events) == 2
    assert json.loads(events[1])["previous_hash"] == json.loads(events[0])["event_hash"]
    retire_snapshot_pin(root, "20240101-old", reason="replacement")
    assert pinned_snapshot_ids(root) == set()
    assert len((root / ".pins" / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    (root / "20240104-latest").mkdir()
    assert _prune_quick_snapshots(root, keep=1) == 2
    assert not (root / "20240101-old").exists()


def test_pin_ledger_tampering_fails_closed(tmp_path):
    root = tmp_path / "snapshots"
    (root / "safe").mkdir(parents=True)
    pin_snapshot(root, "safe", reason="rollback", owner="gate", reference="g1")
    ledger = root / ".pins" / "events.jsonl"
    event = json.loads(ledger.read_text(encoding="utf-8"))
    event["reason"] = "tampered"
    ledger.write_text(json.dumps(event) + "\n", encoding="utf-8")
    assert pinned_snapshot_ids(root) is None


def test_manifest_verifier_is_exact_head_bound(tmp_path):
    import importlib.util

    script = Path(__file__).parents[2] / "scripts" / "verify_recovery_governance_manifest.py"
    spec = importlib.util.spec_from_file_location("manifest_verifier", script)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    (repo / "file").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "one"], check=True)
    baseline = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "file").write_text("two\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "two"], check=True)
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    patch = subprocess.check_output(["git", "-C", str(repo), "diff", "--binary", f"{baseline}..{head}"])
    manifest = {
        "baseline": baseline,
        "merge_base": baseline,
        "candidate_head": head,
        "ordered_commit_list": [head],
        "patch_sha256": __import__("hashlib").sha256(patch).hexdigest(),
        "changed_files": ["file"],
        "diffstat": subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--stat", f"{baseline}..{head}"], text=True
        ),
    }
    assert module.verify_manifest(manifest, repo)["ok"] is True
    manifest["candidate_head"] = baseline
    with pytest.raises(ValueError, match="candidate_head"):
        module.verify_manifest(manifest, repo)


# ---------------------------------------------------------------------------
# REVIEW-3 blockers B1/B2 (run1087) — compatibility + bypass coverage.
# ---------------------------------------------------------------------------


def test_ordinary_task_git_write_passes_without_governed_gate(tmp_path):
    """B1: an ordinary task must keep its normal Git write workflow.

    The terminal governed-mutation gate exists only for tasks carrying a
    side-effectful governance operation; it must not deny routine writes.
    """
    from hermes_cli.recovery_governance import classify_git_mutation, prepare_terminal_mutation

    conn = _conn(tmp_path)
    ordinary = kb.create_task(conn, title="normal coding", assignee="coder")
    assert not is_side_effectful_operation(kb.get_task(conn, ordinary).governance_operation)
    # Classification still fires; the gate just does not apply to this task.
    assert classify_git_mutation("git add -A && git commit -m work") == "git_mutation"
    for command in (
        "git add -A",
        "git commit -m work",
        'FOO=1 git commit -m work',
        "sh -c \"git commit -m work\"",
    ):
        assert prepare_terminal_mutation(
            conn,
            task_id=ordinary,
            run_id=42,
            command=command,
            cwd=str(tmp_path),
            env_type="local",
        ) is None


def test_ordinary_task_real_git_commit_succeeds_end_to_end(tmp_path):
    """B1 end-to-end: a real ``git commit`` runs under an ordinary task."""
    import os

    from hermes_cli.recovery_governance import prepare_terminal_mutation

    repo, first, _second = _git_repo(tmp_path)
    conn = _conn(tmp_path)
    ordinary = kb.create_task(conn, title="normal coding", assignee="coder")
    (repo / "file").write_text("three\n", encoding="utf-8")
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True)
    assert prepare_terminal_mutation(
        conn,
        task_id=ordinary,
        run_id=7,
        command="git commit -m three",
        cwd=str(repo),
        env_type="local",
    ) is None
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "three"],
        check=True,
        env=env,
    )
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert head != first


def test_missing_context_stays_fail_closed_for_classified_mutations(tmp_path):
    """B1 guard: removing the ordinary-task denial must not weaken the gate.

    Governed tasks and missing/non-local context keep their fail-closed
    denials even though ordinary tasks now pass through.
    """
    from hermes_cli.recovery_governance import prepare_terminal_mutation

    conn = _conn(tmp_path)
    with pytest.raises(MutationDenied, match="context"):
        prepare_terminal_mutation(
            conn, task_id=None, run_id=None,
            command='env git reset --hard ' + TARGET,
            cwd=str(tmp_path), env_type="local",
        )
    with pytest.raises(MutationDenied, match="missing"):
        prepare_terminal_mutation(
            conn, task_id="t_unknown", run_id=1,
            command="git commit -m work",
            cwd=str(tmp_path), env_type="local",
        )
    with pytest.raises(MutationDenied, match="non_local"):
        prepare_terminal_mutation(
            conn, task_id=None, run_id=None,
            command="git commit -m work",
            cwd=str(tmp_path), env_type="docker",
        )


def test_classifier_covers_env_prefix_wrapper_and_compound_forms():
    """B2: lexical evasions of classify_git_mutation are classified.

    Env-assignment prefixes, wrapper programs, shell ``-c`` indirection and
    compound commands must reach classification instead of returning None;
    unrecognized shapes fail closed as ``git_mutation``.
    """
    from hermes_cli.recovery_governance import classify_git_mutation

    reset = f"git reset --hard {TARGET}"
    bypass_forms = [
        f"FOO=1 {reset}",
        f"GIT_AUTHOR_NAME=x {reset}",
        f"env {reset}",
        f"env -i PATH=/usr/bin {reset}",
        f"nohup {reset}",
        f"timeout 10 {reset}",
        f"stdbuf -o0 {reset}",
        f"nice -n 5 {reset}",
        f'sh -c "{reset}"',
        f"bash -lc '{reset}'",
        f"/usr/bin/git reset --hard {TARGET}",
        f"cd /repo && {reset}",
        f"echo x | git apply patch.diff",
        f"{reset} && git status --short",
        "sudo git update-ref refs/heads/main " + TARGET,
        "git read-tree -u " + TARGET,
        "git worktree remove ../elsewhere",
    ]
    for form in bypass_forms:
        classified = classify_git_mutation(form)
        assert classified is not None, f"bypass form not classified: {form}"
        if "status" not in form:
            assert classified != "git_mutation" or "apply" in form or "worktree" in form, (
                f"expected semantic class for: {form}"
            )

    # Read-only shapes stay clear even behind wrappers/assignments.
    for form in (
        "git status --short",
        f"FOO=1 git log --oneline -3",
        f"env git diff --stat",
        f'nohup git rev-parse HEAD',
        f'timeout 5 sh -c "git show HEAD"',
    ):
        assert classify_git_mutation(form) is None, form

    # Fail-closed on unrecognized git-touching shapes.
    for form in ("git gc --aggressive", "echo mentioning git in prose"):
        assert classify_git_mutation(form) == "git_mutation", form


def test_terminal_gate_enforces_bypass_form_on_governed_task(tmp_path):
    """B2 end-to-end at the gate: wrapper forms cannot dodge the boundary.

    An env-prefixed reset against a governed task reaches the structured
    policy checks (and is denied here because no policy/gate was installed),
    exactly like the plain form.
    """
    from hermes_cli.recovery_governance import prepare_terminal_mutation

    conn = _conn(tmp_path)
    task_id = _task(conn)
    _gate(conn, task_id)
    for command in (
        f"git reset --hard {TARGET}",
        f"FOO=1 git reset --hard {TARGET}",
        f"env git reset --hard {TARGET}",
        f"nohup sh -c 'git reset --hard {TARGET}'",
    ):
        with pytest.raises(MutationDenied):
            prepare_terminal_mutation(
                conn,
                task_id=task_id,
                run_id=1,
                command=command,
                cwd=str(tmp_path),
                env_type="local",
            )
