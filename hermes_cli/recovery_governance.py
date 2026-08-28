"""Fail-closed recovery governance primitives.

This module is deliberately small and storage-oriented.  It does not infer
authority from prompts, comments, task authors, or status labels.  A human
comment may be retained as provenance, but only an explicit ``YES`` that has
been materialized into the canonical authorization table is executable.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Union


AUTHORIZED = "AUTHORIZED"
SIDE_EFFECT_RESERVED = "SIDE_EFFECT_RESERVED"
SIDE_EFFECT_STARTED = "SIDE_EFFECT_STARTED"
COMPLETED = "COMPLETED"

AUTH_VERSION = 1
SIDE_EFFECTFUL_OPERATIONS = frozenset({
    "recovery", "update", "deploy", "restart", "promotion",
    "traffic_switch", "git_mutation",
})
GIT_MUTATIONS = frozenset({
    "move_ref", "rewrite_worktree", "merge", "fetch_merge", "pull",
    "reset", "checkout_move", "rebase", "stash_lifecycle", "restore",
    "read_tree", "update_ref",
})
_FULL_SHA = re.compile(r"^[0-9a-fA-F]{40}$")


class MutationDenied(PermissionError):
    """Raised when a structured executor policy rejects an operation."""


class SnapshotPinError(ValueError):
    """Raised for unsafe or invalid snapshot pin operations."""


@dataclass(frozen=True)
class ShaValidation:
    value: str
    valid: bool
    authoritative: bool
    reason: Optional[str] = None


@dataclass(frozen=True)
class MutationPolicy:
    repo: str
    from_sha: str
    to_sha: str
    allowed_operations: tuple[str, ...]
    forbidden_operations: tuple[str, ...]
    max_side_effects: int
    gate_id: str
    gate_nonce: str
    task_id: str
    candidate_identity: Optional[str] = None


def normalize_operation(operation: Optional[str]) -> Optional[str]:
    value = str(operation or "").strip().lower().replace("-", "_").replace(" ", "_")
    return value or None


def is_side_effectful_operation(operation: Optional[str]) -> bool:
    return normalize_operation(operation) in SIDE_EFFECTFUL_OPERATIONS


def ensure_governance_schema(conn: sqlite3.Connection) -> None:
    """Install only additive governance tables/columns on a board connection."""
    conn.execute(
        """CREATE TABLE IF NOT EXISTS recovery_authorizations (
            gate_id TEXT PRIMARY KEY,
            decision TEXT NOT NULL,
            scope TEXT NOT NULL,
            task_id TEXT NOT NULL,
            candidate_from_sha TEXT,
            candidate_to_sha TEXT,
            authority_ref TEXT NOT NULL,
            review_run_id TEXT,
            nonce TEXT NOT NULL UNIQUE,
            issued_at INTEGER NOT NULL,
            expires_at INTEGER,
            consumption_state TEXT NOT NULL,
            revoked_at INTEGER,
            revocation_reason TEXT,
            authorization_version INTEGER NOT NULL,
            provenance TEXT NOT NULL,
            reserved_at INTEGER,
            side_effect_started_at INTEGER,
            completed_at INTEGER,
            completion_outcome TEXT
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS recovery_side_effects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gate_id TEXT NOT NULL,
            task_id TEXT NOT NULL,
            run_id INTEGER,
            operation TEXT NOT NULL,
            state TEXT NOT NULL,
            started_at INTEGER,
            ended_at INTEGER,
            error TEXT,
            UNIQUE(gate_id, task_id, run_id)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS recovery_mutation_policies (
            task_id TEXT PRIMARY KEY,
            repo TEXT NOT NULL,
            from_sha TEXT NOT NULL,
            to_sha TEXT NOT NULL,
            allowed_operations TEXT NOT NULL,
            forbidden_operations TEXT NOT NULL,
            max_side_effects INTEGER NOT NULL,
            gate_id TEXT NOT NULL,
            gate_nonce TEXT NOT NULL,
            candidate_identity TEXT,
            created_at INTEGER NOT NULL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recovery_auth_task ON recovery_authorizations(task_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_recovery_effect_task ON recovery_side_effects(task_id, run_id)")
    task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
    additions = (
        ("governance_operation", "governance_operation TEXT"),
        ("candidate_from_sha", "candidate_from_sha TEXT"),
        ("candidate_to_sha", "candidate_to_sha TEXT"),
        ("authority_gate_id", "authority_gate_id TEXT"),
        ("explicit_blocked", "explicit_blocked INTEGER NOT NULL DEFAULT 0"),
    )
    for name, ddl in additions:
        if name not in task_cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {ddl}")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_authority_gate ON tasks(authority_gate_id)")


def install_mutation_policy(conn: sqlite3.Connection, policy: MutationPolicy) -> None:
    """Persist the exact executor allowlist bound to one task and gate."""
    validate_declared_sha(policy.from_sha, authoritative=True, repo=policy.repo)
    validate_declared_sha(policy.to_sha, authoritative=True, repo=policy.repo)
    gate = conn.execute(
        "SELECT nonce, task_id, gate_id, consumption_state, revoked_at FROM recovery_authorizations WHERE gate_id=?",
        (policy.gate_id,),
    ).fetchone()
    if not gate or gate["task_id"] != policy.task_id or gate["nonce"] != policy.gate_nonce:
        raise ValueError("mutation policy is not bound to the canonical gate/task nonce")
    if gate["revoked_at"] is not None or gate["consumption_state"] != AUTHORIZED:
        raise ValueError("mutation policy requires an unused, non-revoked authority")
    conn.execute(
        """INSERT OR REPLACE INTO recovery_mutation_policies(
            task_id, repo, from_sha, to_sha, allowed_operations,
            forbidden_operations, max_side_effects, gate_id, gate_nonce,
            candidate_identity, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (policy.task_id, policy.repo, policy.from_sha, policy.to_sha,
         json.dumps(list(policy.allowed_operations)), json.dumps(list(policy.forbidden_operations)),
         int(policy.max_side_effects), policy.gate_id, policy.gate_nonce,
         policy.candidate_identity, int(time.time())),
    )


def load_mutation_policy(conn: sqlite3.Connection, task_id: str) -> MutationPolicy:
    row = conn.execute("SELECT * FROM recovery_mutation_policies WHERE task_id=?", (task_id,)).fetchone()
    if row is None:
        raise MutationDenied("mutation_policy_missing")
    gate = conn.execute("SELECT nonce, consumption_state, revoked_at FROM recovery_authorizations WHERE gate_id=?", (row["gate_id"],)).fetchone()
    if gate is None or gate["nonce"] != row["gate_nonce"]:
        raise MutationDenied("mutation_policy_gate_mismatch")
    if gate["revoked_at"] is not None or gate["consumption_state"] != SIDE_EFFECT_RESERVED:
        raise MutationDenied("mutation_policy_authority_not_reserved")
    try:
        allowed = tuple(str(x) for x in json.loads(row["allowed_operations"]))
        forbidden = tuple(str(x) for x in json.loads(row["forbidden_operations"]))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise MutationDenied("mutation_policy_malformed") from exc
    return MutationPolicy(
        repo=row["repo"], from_sha=row["from_sha"], to_sha=row["to_sha"],
        allowed_operations=allowed, forbidden_operations=forbidden,
        max_side_effects=int(row["max_side_effects"]), gate_id=row["gate_id"],
        gate_nonce=row["gate_nonce"], task_id=task_id,
        candidate_identity=row["candidate_identity"],
    )


def validate_declared_sha(
    value: Optional[str],
    *,
    authoritative: bool,
    repo: Optional[Union[str, Path]] = None,
) -> ShaValidation:
    """Validate a declared Git/evidence identity.

    Syntactic layer: an authoritative SHA must be exactly 40 hexadecimal
    characters. Blocker B4 (review1086 finding 4): when ``repo`` is bound,
    the authoritative path additionally resolves the text as a real Git
    object (``git cat-file -e``), so arbitrary 40-hex strings that name
    nothing in the repository are rejected. Historical/legacy readers pass
    ``authoritative=False`` and keep receiving a readable, flagged result.
    """
    text = str(value or "").strip()
    valid = bool(_FULL_SHA.fullmatch(text))
    if authoritative and not valid:
        raise ValueError("authoritative git/evidence SHA must be exactly 40 hexadecimal characters")
    if authoritative and valid and repo is not None:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "-e", f"{text}^{{object}}"],
                check=True, capture_output=True, timeout=10,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            raise ValueError(
                f"authoritative SHA does not resolve to a Git object in {repo}"
            ) from exc
        if proc.returncode != 0:
            raise ValueError(
                f"authoritative SHA does not resolve to a Git object in {repo}"
            )
    return ShaValidation(
        value=text,
        valid=valid,
        authoritative=authoritative and valid,
        reason=None if valid else "malformed_or_truncated_sha",
    )


def validate_run_metadata(metadata: Optional[dict[str, Any]], *, authoritative: bool = True) -> Optional[dict[str, Any]]:
    """Validate Git/evidence identities while keeping historical rows readable.

    New writers fail closed for ``head_after`` and explicit candidate SHA
    fields.  Readers can pass ``authoritative=False`` and receive a flagged
    copy for legacy malformed/truncated records.
    """
    if metadata is None:
        return None
    if not isinstance(metadata, dict):
        if authoritative:
            raise ValueError("run metadata must be an object")
        return {"_governance_flags": ["malformed_metadata"]}
    result = dict(metadata)
    flags: list[str] = []
    for key in ("head_after", "candidate_from_sha", "candidate_to_sha"):
        if key not in result or result[key] in (None, ""):
            continue
        checked = validate_declared_sha(result[key], authoritative=authoritative)
        if not checked.valid:
            flags.append(f"{key}:malformed_or_truncated_sha")
    if flags:
        result["_governance_flags"] = flags
    return result


def materialize_human_gate(
    conn: sqlite3.Connection,
    *,
    gate_id: str,
    decision: str,
    scope: str,
    task_id: str,
    candidate_from_sha: Optional[str],
    candidate_to_sha: Optional[str],
    authority_ref: str,
    review_run_id: Optional[str] = None,
    nonce: Optional[str] = None,
    issued_at: Optional[int] = None,
    expires_at: Optional[int] = None,
    provenance: Optional[dict[str, Any]] = None,
    repo: Optional[Union[str, Path]] = None,
) -> str:
    """Materialize a previously validated human YES into executable authority."""
    if decision != "YES":
        raise ValueError("only an explicit YES can materialize executable authority")
    if not gate_id or not scope or not task_id or not authority_ref:
        raise ValueError("gate_id, scope, task_id, and authority_ref are required")
    if not isinstance(provenance, dict) or provenance.get("validated") is not True:
        raise ValueError("human evidence provenance must explicitly be marked validated")
    if candidate_from_sha is not None:
        validate_declared_sha(candidate_from_sha, authoritative=True, repo=repo)
    if candidate_to_sha is not None:
        validate_declared_sha(candidate_to_sha, authoritative=True, repo=repo)
    now = int(time.time()) if issued_at is None else int(issued_at)
    if expires_at is not None and int(expires_at) <= now:
        raise ValueError("authorization expiry must be in the future")
    nonce = nonce or secrets.token_urlsafe(24)
    payload = json.dumps(provenance, sort_keys=True, separators=(",", ":"))
    from hermes_cli.kanban_db import write_txn

    # Terminal statuses that can never host a new gate. Placing it here as
    # a narrow, deterministic denial rather than rewriting the broader B1-B5
    # model keeps the remediation bounded while blocking retroauthorization
    # for superseded/archived history (B6-R3).
    _TERMINAL_DENIED_STATUSES: tuple[str, ...] = ("done", "archived")

    def work() -> str:
        # Blocker B3 (review1086 finding 3): the gate and its task binding are
        # one atomic unit. The target task must exist; a duplicate gate_id or
        # reused nonce fails instead of being silently swallowed; and the
        # UPDATE must actually bind exactly one row — any failure rolls back
        # BOTH statements so no orphan/partial auth row can survive.
        # B6-R3: superseded historical tasks (done/archived) must not be
        # retroauthorizable — the SELECT is now status-filtered.
        row = conn.execute(
            "SELECT status FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"target task does not exist: {task_id}")
        if row["status"] in _TERMINAL_DENIED_STATUSES:
            raise ValueError(
                f"target task status is terminal and cannot be retroauthorized: {task_id} [{row['status']}]"
            )
        conn.execute(
            """INSERT INTO recovery_authorizations(
                gate_id, decision, scope, task_id, candidate_from_sha,
                candidate_to_sha, authority_ref, review_run_id, nonce,
                issued_at, expires_at, consumption_state, authorization_version,
                provenance
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (gate_id, decision, scope, task_id, candidate_from_sha, candidate_to_sha,
             authority_ref, review_run_id, nonce, now, expires_at, AUTHORIZED,
             AUTH_VERSION, payload),
        )
        cur = conn.execute(
            "UPDATE tasks SET authority_gate_id=? WHERE id=?",
            (gate_id, task_id),
        )
        if cur.rowcount != 1:
            raise ValueError("gate+task binding failed; transaction rolled back")
        return gate_id

    if getattr(conn, "in_transaction", False):
        return work()
    with write_txn(conn):
        return work()


def revoke_authorization(conn: sqlite3.Connection, gate_id: str, *, reason: str) -> bool:
    """Durably revoke a grant; revocation is never undone by retry/reclaim."""
    if not reason or not str(reason).strip():
        raise ValueError("revocation reason is required")
    from hermes_cli.kanban_db import write_txn
    def work() -> bool:
        cur = conn.execute(
            "UPDATE recovery_authorizations SET revoked_at=?, revocation_reason=? "
            "WHERE gate_id=? AND revoked_at IS NULL",
            (int(time.time()), str(reason).strip(), gate_id),
        )
        return cur.rowcount == 1
    if getattr(conn, "in_transaction", False):
        return work()
    with write_txn(conn):
        return work()


def _task_row(conn: sqlite3.Connection, task_id: str):
    return conn.execute(
        "SELECT id, governance_operation, candidate_from_sha, candidate_to_sha, authority_gate_id "
        "FROM tasks WHERE id=?", (task_id,)
    ).fetchone()


def ready_transition_authority(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    source_status: str,
) -> Optional[str]:
    """Gate every transition into READY/claimable state on durable authority.

    Blocker B2 (review1086 finding 2): ``unblock_task``,
    ``reopen_review_task``, and ``reconcile_orphaned_running`` all wrote
    READY without consulting the authorization ledger; claim was the only
    later defense. This predicate is the shared fail-closed edge:

    * explicit-blocked tasks stay blocked — a revoked gate must never
      launder an explicit human hold back into a claimable state;
    * side-effectful tasks without valid (bound, unused, non-revoked)
      authority are denied with a reason string;
    * ordinary non-governed tasks return ``None`` (allowed).

    Returns ``None`` when the transition may proceed, otherwise the denial
    reason. Callers must keep the task in its current (non-READY) status.
    """
    row = conn.execute(
        "SELECT explicit_blocked, governance_operation FROM tasks WHERE id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        return "task_missing"
    if bool(row["explicit_blocked"]):
        # Sticky explicit block: only a fresh, validated materialization or an
        # explicit operator unblock of a NON-governed task may clear it. For a
        # governed task whose authority is gone, sticky wins over unblock.
        ok, reason = authority_status(conn, task_id)
        if not ok:
            return f"explicit_sticky_block:{reason}"
        return None
    if not is_side_effectful_operation(row["governance_operation"]):
        return None
    ok, reason = authority_status(conn, task_id)
    if not ok:
        return reason
    return None


def authority_status(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    operation: Optional[str] = None,
    scope: Optional[str] = None,
    from_sha: Optional[str] = None,
    to_sha: Optional[str] = None,
) -> tuple[bool, Optional[str]]:
    row = _task_row(conn, task_id)
    if row is None:
        return False, "task_missing"
    op = normalize_operation(operation or row["governance_operation"])
    if not is_side_effectful_operation(op):
        return True, None
    gate_id = row["authority_gate_id"]
    if not gate_id:
        return False, "authority_missing"
    gate = conn.execute("SELECT * FROM recovery_authorizations WHERE gate_id=?", (gate_id,)).fetchone()
    if gate is None or gate["task_id"] != task_id:
        return False, "authority_candidate_mismatch"
    if gate["decision"] != "YES":
        return False, "authority_missing"
    if gate["revoked_at"] is not None:
        return False, "authority_revoked"
    if gate["expires_at"] is not None and int(gate["expires_at"]) <= int(time.time()):
        return False, "authority_expired"
    if gate["consumption_state"] != AUTHORIZED:
        return False, "authority_consumed"
    expected_scope = scope or op
    if gate["scope"] not in (expected_scope, "recovery", "all"):
        return False, "authority_scope_mismatch"
    # Blocker B1 (review1086 finding 1): candidate binding is MANDATORY for
    # governed operations. A side-effectful task that does not declare its own
    # from/to SHAs can never be authorized by a gate carrying arbitrary
    # candidate identity — the binding must exist on the task row itself and
    # match the gate exactly. Missing binding denies, it does not default.
    expected_from = from_sha or row["candidate_from_sha"]
    expected_to = to_sha or row["candidate_to_sha"]
    if not expected_from or not expected_to:
        return False, "authority_candidate_binding_missing"
    if gate["candidate_from_sha"] != expected_from:
        return False, "authority_candidate_mismatch"
    if gate["candidate_to_sha"] != expected_to:
        return False, "authority_candidate_mismatch"
    return True, None


def _reserve_in_txn(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> bool:
    ok, _ = authority_status(conn, task_id)
    if not ok:
        return False
    row = _task_row(conn, task_id)
    if row is None or not is_side_effectful_operation(row["governance_operation"]):
        return True
    now = int(time.time())
    cur = conn.execute(
        """UPDATE recovery_authorizations
           SET consumption_state=?, reserved_at=?
         WHERE gate_id=? AND task_id=? AND consumption_state=?
           AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)""",
        (SIDE_EFFECT_RESERVED, now, row["authority_gate_id"], task_id, AUTHORIZED, now),
    )
    if cur.rowcount != 1:
        return False
    conn.execute(
        """INSERT INTO recovery_side_effects(gate_id, task_id, run_id, operation, state)
           VALUES (?, ?, ?, ?, ?)""",
        (row["authority_gate_id"], task_id, run_id, row["governance_operation"], SIDE_EFFECT_RESERVED),
    )
    return True


def reserve_authority(conn: sqlite3.Connection, task_id: str, *, run_id: Optional[int] = None) -> bool:
    if getattr(conn, "in_transaction", False):
        return _reserve_in_txn(conn, task_id, run_id)
    from hermes_cli.kanban_db import write_txn
    with write_txn(conn):
        return _reserve_in_txn(conn, task_id, run_id)


def mark_side_effect_started(conn: sqlite3.Connection, task_id: str, *, run_id: int, operation: str) -> bool:
    from hermes_cli.kanban_db import write_txn
    def work() -> bool:
        row = _task_row(conn, task_id)
        if row is None or not is_side_effectful_operation(row["governance_operation"]):
            return False
        now = int(time.time())
        cur = conn.execute(
            "UPDATE recovery_authorizations SET consumption_state=?, side_effect_started_at=? "
            "WHERE gate_id=? AND task_id=? AND consumption_state=?",
            (SIDE_EFFECT_STARTED, now, row["authority_gate_id"], task_id, SIDE_EFFECT_RESERVED),
        )
        if cur.rowcount != 1:
            return False
        conn.execute(
            "UPDATE recovery_side_effects SET state=?, started_at=?, operation=? "
            "WHERE gate_id=? AND task_id=? AND run_id IS ?",
            (SIDE_EFFECT_STARTED, now, operation, row["authority_gate_id"], task_id, run_id),
        )
        return True
    if getattr(conn, "in_transaction", False):
        return work()
    with write_txn(conn):
        return work()


def complete_side_effect(conn: sqlite3.Connection, task_id: str, *, run_id: int, outcome: str) -> bool:
    from hermes_cli.kanban_db import write_txn
    def work() -> bool:
        row = _task_row(conn, task_id)
        if row is None or not is_side_effectful_operation(row["governance_operation"]):
            return False
        now = int(time.time())
        cur = conn.execute(
            "UPDATE recovery_authorizations SET consumption_state=?, completed_at=?, completion_outcome=? "
            "WHERE gate_id=? AND task_id=? AND consumption_state=?",
            (COMPLETED, now, outcome, row["authority_gate_id"], task_id, SIDE_EFFECT_STARTED),
        )
        if cur.rowcount != 1:
            return False
        conn.execute(
            "UPDATE recovery_side_effects SET state=?, ended_at=?, error=? "
            "WHERE gate_id=? AND task_id=? AND run_id IS ?",
            (COMPLETED, now, outcome if outcome != "success" else None, row["authority_gate_id"], task_id, run_id),
        )
        return True
    if getattr(conn, "in_transaction", False):
        return work()
    with write_txn(conn):
        return work()


def can_retry_task(conn: sqlite3.Connection, task_id: str) -> bool:
    row = _task_row(conn, task_id)
    if row is None or not is_side_effectful_operation(row["governance_operation"]):
        return True
    gate = conn.execute("SELECT consumption_state, revoked_at FROM recovery_authorizations WHERE gate_id=?", (row["authority_gate_id"],)).fetchone()
    return bool(gate and gate["revoked_at"] is None and gate["consumption_state"] == AUTHORIZED)


def enforce_mutation(
    policy: MutationPolicy,
    *,
    operation: str,
    repo: str,
    from_sha: str,
    to_sha: str,
    side_effect_count: int = 1,
) -> None:
    """Enforce semantic mutation classes, including read-tree/update-ref aliases."""
    op = normalize_operation(operation)
    if op not in GIT_MUTATIONS:
        raise MutationDenied(f"unknown_mutation_operation:{op}")
    if repo != policy.repo or from_sha != policy.from_sha or to_sha != policy.to_sha:
        raise MutationDenied("candidate_binding_mismatch")
    if op in set(policy.forbidden_operations) or op not in set(policy.allowed_operations):
        raise MutationDenied(f"mutation_not_allowlisted:{op}")
    if side_effect_count < 1 or side_effect_count > policy.max_side_effects:
        raise MutationDenied("side_effect_budget_exceeded")


# Read-only Git subcommands: never a governed mutation on their own (B6
# carve-out). Anything not listed here falls through to semantic mutation
# classification and, failing that, the conservative generic class.
_GIT_READ_ONLY_SUBCOMMANDS = frozenset({
    "status", "log", "diff", "show", "rev-parse", "cat-file", "ls-files",
    "ls-tree", "describe", "blame", "grep", "help", "version",
    "check-ref-format", "for-each-ref", "verify-commit", "verify-tag",
    "count-objects", "rev-list", "merge-base", "shortlog", "name-rev",
})


def classify_git_mutation(command: str) -> Optional[str]:
    """Classify Git writes semantically so aliases cannot evade a regex denylist.

    Blocker B6 (review1086 finding 6): only potentially-mutating Git usage is
    classified as governed. Genuinely read-only plumbing/porcelain (``git
    status``, ``log``, ``diff``, ``rev-parse``, ``cat-file``, ...) returns
    ``None`` so safe ordinary terminal usage never reaches the structured
    policy boundary. A command mixing read-only and mutating invocations
    (``git status && git reset --hard X``) is classified by its worst member,
    so composition cannot launder a mutation through a read-only prefix.
    """
    text = str(command or "").lower()
    if not re.search(r"(?:^|[;&|\n(])\s*(?:sudo\s+)?git\s+", text):
        return None
    # Every ``git`` invocation in the command must be read-only for the
    # carve-out to apply; one mutating subcommand governs the whole command.
    subcommands = re.findall(
        r"(?:^|[;&|\n(])\s*(?:sudo\s+)?git\s+(?:--?\S+\s+)*([a-z][a-z0-9-]*)",
        text,
    )
    if subcommands and all(sc in _GIT_READ_ONLY_SUBCOMMANDS for sc in subcommands):
        return None
    if re.search(r"\bgit\s+read-tree\b", text):
        return "read_tree"
    if re.search(r"\bgit\s+update-ref\b", text):
        return "update_ref"
    if re.search(r"\bgit\s+reset\b", text):
        return "reset"
    if re.search(r"\bgit\s+(checkout|switch)\b", text):
        return "checkout_move"
    if re.search(r"\bgit\s+rebase\b", text):
        return "rebase"
    if re.search(r"\bgit\s+(pull|fetch)\b", text):
        return "pull" if "git pull" in text else "fetch_merge"
    if re.search(r"\bgit\s+merge\b", text):
        return "merge"
    if re.search(r"\bgit\s+stash\b", text):
        return "stash_lifecycle"
    if re.search(r"\bgit\s+(restore|worktree)\b", text):
        return "restore" if "git restore" in text else "rewrite_worktree"
    return "git_mutation"


def prepare_terminal_mutation(
    conn: sqlite3.Connection, *, task_id: str, run_id: int, command: str, cwd: str,
) -> Optional[str]:
    """Real terminal preflight for governed worker Git commands.

    Ordinary tasks and read-only commands are unchanged.  A governed task
    must have a durable policy, exact repository/candidate binding, and a
    reserved gate before the terminal can cross into Git mutation.
    """
    operation = classify_git_mutation(command)
    if operation is None:
        return None
    row = _task_row(conn, task_id)
    if row is None or not is_side_effectful_operation(row["governance_operation"]):
        return None
    policy = load_mutation_policy(conn, task_id)
    repo = str(Path(cwd).resolve())
    if repo != str(Path(policy.repo).resolve()):
        raise MutationDenied("mutation_repo_mismatch")
    try:
        import subprocess
        current = subprocess.run(
            ["git", "-C", repo, "rev-parse", "HEAD"],
            check=True, capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except Exception as exc:
        raise MutationDenied("mutation_repo_identity_unavailable") from exc
    declared = re.findall(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])", command.lower())
    target = declared[-1] if declared else ""
    if not target:
        raise MutationDenied("mutation_target_sha_missing")
    enforce_mutation(policy, operation=operation, repo=repo, from_sha=current, to_sha=target)
    if not mark_side_effect_started(conn, task_id, run_id=run_id, operation=operation):
        raise MutationDenied("authority_not_reserved")
    return operation


def execute_guarded_mutation(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    run_id: int,
    policy: MutationPolicy,
    operation: str,
    repo: str,
    from_sha: str,
    to_sha: str,
    effect: Callable[[], Any],
) -> Any:
    """Validate policy, burn authority at side-effect start, then execute.

    The callback is intentionally the only place where the caller performs a
    mutation.  If it crashes after STARTED, the grant remains non-reusable;
    callers must obtain a new gate before retrying.
    """
    enforce_mutation(
        policy, operation=operation, repo=repo, from_sha=from_sha, to_sha=to_sha,
    )
    if not mark_side_effect_started(conn, task_id, run_id=run_id, operation=operation):
        raise MutationDenied("authority_not_reserved")
    try:
        result = effect()
    except Exception as exc:
        complete_side_effect(conn, task_id, run_id=run_id, outcome="failed_after_side_effect")
        raise
    complete_side_effect(conn, task_id, run_id=run_id, outcome="success")
    return result


def _safe_snapshot_id(snapshot_id: str) -> str:
    value = str(snapshot_id or "")
    if not value or value in {".", ".."} or "/" in value or "\\" in value or "\x00" in value:
        raise SnapshotPinError("unsafe snapshot identity")
    return value


def _pins_dir(root: Path) -> Path:
    return Path(root).resolve() / ".pins"


def _pin_ledger_path(root: Path, sid: str) -> Path:
    return _pins_dir(Path(root)) / f"{sid}.jsonl"


def _append_ledger_event(path: Path, event: dict[str, Any]) -> None:
    """Atomically append one event line to a ledger file.

    Append-only invariant: the tmp file is written from the FULL existing
    content plus exactly one new line, then atomically renamed over the
    target. A crash mid-write leaves either the old file or the new
    complete file — never a truncated or duplicated ledger.
    """
    try:
        existing = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        existing = ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    line = json.dumps(event, sort_keys=True) + "\n"
    tmp = path.with_suffix(".jsonl.partial")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(existing + line)
        fh.flush()
        import os as _os
        _os.fsync(fh.fileno())
    tmp.replace(path)


def pin_snapshot(root: Path, snapshot_id: str, *, reason: str, owner: str, reference: str,
                 created_at: Optional[int] = None, expires_at: Optional[int] = None,
                 manifest_hash: Optional[str] = None) -> Path:
    """Append a PIN event to the durable append-only pin ledger.

    Blocker B8 (review1086 finding 8): pins are no longer a mutable
    per-snapshot JSON blob that a later write can silently overwrite or
    rewrite. Every state change — pin and retirement alike — is an appended,
    never-mutated ledger line. History is preserved across multiple
    pin/retire cycles for the same snapshot id.
    """
    sid = _safe_snapshot_id(snapshot_id)
    base = Path(root).resolve()
    target = (base / sid).resolve()
    if target.parent != base or not target.is_dir():
        raise SnapshotPinError("snapshot identity does not resolve beneath snapshot root")
    if not reason or not owner or not reference:
        raise SnapshotPinError("pin reason, owner, and reference are required")
    pins = _pins_dir(base)
    pins.mkdir(parents=True, exist_ok=True)
    path = _pin_ledger_path(base, sid)
    event = {
        "event": "PIN",
        "snapshot_id": sid,
        "reason": reason,
        "owner": owner,
        "reference": reference,
        "created_at": int(time.time()) if created_at is None else int(created_at),
        "expires_at": expires_at,
        "manifest_hash": manifest_hash,
        "seq": 0,
    }
    # seq = current event count; the append helper rewrites tmp from the full
    # existing ledger plus one line, so history can never be truncated.
    try:
        existing = path.read_text(encoding="utf-8").splitlines()
        event["seq"] = len([ln for ln in existing if ln.strip()])
    except FileNotFoundError:
        pass
    _append_ledger_event(path, event)
    return path


def _read_pin_events(root: Path, sid: str) -> Optional[list[dict[str, Any]]]:
    """Read one snapshot's ledger; None means malformed/tampered state."""
    path = _pin_ledger_path(Path(root), sid)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        return None
    events: list[dict[str, Any]] = []
    for lineno, ln in enumerate(raw.splitlines()):
        if not ln.strip():
            continue
        try:
            data = json.loads(ln)
        except (ValueError, TypeError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("snapshot_id") != sid:
            return None  # tampered/misfiled ledger line
        if data.get("event") not in ("PIN", "RETIRE"):
            return None
        expected_seq = len(events)
        try:
            if int(data.get("seq")) != expected_seq:
                return None  # gap/reorder/duplication => tampered ledger
        except (TypeError, ValueError):
            return None
        events.append(data)
    return events


def pinned_snapshot_ids(root: Path) -> Optional[set[str]]:
    """Return active pins; None means malformed pin state and prune must stop."""
    root = Path(root)
    pins = _pins_dir(root)
    if not pins.exists():
        return set()
    active: set[str] = set()
    now = int(time.time())
    try:
        for path in sorted(pins.glob("*.jsonl")):
            sid = path.name[: -len(".jsonl")]
            _safe_snapshot_id(sid)
            events = _read_pin_events(root, sid)
            if events is None:
                return None
            if not events:
                continue
            latest = events[-1]
            if latest["event"] != "PIN":
                continue  # explicitly retired
            expiry = latest.get("expires_at")
            if expiry is not None and int(expiry) <= now:
                continue
            if not latest.get("reason") or not latest.get("owner") or not latest.get("reference"):
                return None
            active.add(sid)
    except (OSError, ValueError, TypeError):
        return None
    return active


def retire_snapshot_pin(root: Path, snapshot_id: str, *, reason: str) -> None:
    """Append a RETIRE event; prior PIN history is never rewritten."""
    sid = _safe_snapshot_id(snapshot_id)
    root = Path(root)
    path = _pin_ledger_path(root, sid)
    events = _read_pin_events(root, sid)
    if events is None:
        raise SnapshotPinError("malformed snapshot pin ledger")
    if not events:
        raise SnapshotPinError("snapshot pin not found")
    latest = events[-1]
    if latest["event"] == "RETIRE":
        raise SnapshotPinError("snapshot pin already retired")
    if not reason or not str(reason).strip():
        raise SnapshotPinError("retirement reason is required")
    event = {
        "event": "RETIRE",
        "snapshot_id": sid,
        "reason": str(reason).strip(),
        "retired_at": int(time.time()),
        "seq": len(events),
    }
    _append_ledger_event(path, event)
