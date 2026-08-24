"""Fail-closed recovery governance primitives.

This module is deliberately small and storage-oriented.  It does not infer
authority from prompts, comments, task authors, or status labels.  A human
comment may be retained as provenance, but only an explicit ``YES`` that has
been materialized into the canonical authorization table is executable.
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import secrets
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional


AUTHORIZED = "AUTHORIZED"
SIDE_EFFECT_RESERVED = "SIDE_EFFECT_RESERVED"
SIDE_EFFECT_STARTED = "SIDE_EFFECT_STARTED"
COMPLETED = "COMPLETED"

AUTH_VERSION = 1
DEFAULT_AUTH_TTL_SECONDS = 900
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
    value: Optional[str], *, authoritative: bool,
    repo: Optional[str | Path] = None,
    expected_type: str = "commit",
) -> ShaValidation:
    text = str(value or "").strip()
    valid = bool(_FULL_SHA.fullmatch(text))
    if authoritative and not valid:
        raise ValueError("authoritative git/evidence SHA must be exactly 40 hexadecimal characters")
    if not valid:
        return ShaValidation(
            value=text, valid=False, authoritative=False,
            reason="malformed_or_truncated_sha",
        )
    if repo is None:
        return ShaValidation(value=text, valid=True, authoritative=authoritative)
    try:
        probe = subprocess.run(
            ["git", "-C", str(Path(repo).resolve()), "cat-file", "-t", text],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if authoritative:
            raise ValueError("authoritative git object resolution failed") from exc
        return ShaValidation(value=text, valid=False, authoritative=False, reason="unknown_git_object")
    if probe.returncode != 0:
        if authoritative:
            raise ValueError("authoritative SHA is not an existing Git object")
        return ShaValidation(value=text, valid=False, authoritative=False, reason="unknown_git_object")
    object_type = probe.stdout.strip()
    if expected_type and object_type != expected_type:
        if authoritative:
            raise ValueError(f"authoritative SHA must resolve to a {expected_type}")
        return ShaValidation(value=text, valid=False, authoritative=False, reason="wrong_git_object_type")
    return ShaValidation(
        value=text,
        valid=valid,
        authoritative=authoritative,
        reason=None,
    )


def validate_run_metadata(
    metadata: Optional[dict[str, Any]], *, authoritative: bool = True,
    repo: Optional[str | Path] = None,
) -> Optional[dict[str, Any]]:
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
        checked = validate_declared_sha(
            result[key], authoritative=authoritative, repo=repo,
        )
        if not checked.valid:
            flags.append(f"{key}:{checked.reason or 'invalid_git_identity'}")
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
) -> str:
    """Materialize a previously validated human YES into executable authority."""
    if decision != "YES":
        raise ValueError("only an explicit YES can materialize executable authority")
    if not gate_id or not scope or not task_id or not authority_ref:
        raise ValueError("gate_id, scope, task_id, and authority_ref are required")
    if not isinstance(provenance, dict) or provenance.get("validated") is not True:
        raise ValueError("human evidence provenance must explicitly be marked validated")
    now = int(time.time()) if issued_at is None else int(issued_at)
    expiry = int(expires_at) if expires_at is not None else now + DEFAULT_AUTH_TTL_SECONDS
    if expiry <= now:
        raise ValueError("authorization expiry must be in the future")
    nonce = nonce or secrets.token_urlsafe(24)
    payload = json.dumps(provenance, sort_keys=True, separators=(",", ":"))

    def work() -> str:
        task = conn.execute(
            "SELECT id, governance_operation, candidate_from_sha, candidate_to_sha, authority_gate_id "
            "FROM tasks WHERE id=?", (task_id,),
        ).fetchone()
        if task is None:
            raise ValueError("authority task does not exist")
        operation = normalize_operation(task["governance_operation"])
        if is_side_effectful_operation(operation):
            if not candidate_from_sha or not candidate_to_sha:
                raise ValueError("candidate identity is required for governed authority")
            if not task["candidate_from_sha"] or not task["candidate_to_sha"]:
                raise ValueError("task candidate identity is missing")
            if task["candidate_from_sha"] != candidate_from_sha or task["candidate_to_sha"] != candidate_to_sha:
                raise ValueError("gate/task candidate mismatch")
        if candidate_from_sha is not None:
            validate_declared_sha(candidate_from_sha, authoritative=True)
        if candidate_to_sha is not None:
            validate_declared_sha(candidate_to_sha, authoritative=True)
        if task["authority_gate_id"] and task["authority_gate_id"] != gate_id:
            raise ValueError("task is already bound to a different gate")
        try:
            conn.execute(
                """INSERT INTO recovery_authorizations(
                    gate_id, decision, scope, task_id, candidate_from_sha,
                    candidate_to_sha, authority_ref, review_run_id, nonce,
                    issued_at, expires_at, consumption_state, authorization_version,
                    provenance
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (gate_id, decision, scope, task_id, candidate_from_sha, candidate_to_sha,
                 authority_ref, review_run_id, nonce, now, expiry, AUTHORIZED,
                 AUTH_VERSION, payload),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("authority_nonce_conflict") from exc
        cur = conn.execute(
            "UPDATE tasks SET authority_gate_id=? WHERE id=? AND authority_gate_id IS NULL",
            (gate_id, task_id),
        )
        if cur.rowcount != 1:
            raise ValueError("task authority binding failed")
        return gate_id

    from hermes_cli.kanban_db import write_txn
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
    if int(gate["authorization_version"] or 0) != AUTH_VERSION:
        return False, "authority_version_mismatch"
    if gate["expires_at"] is not None and int(gate["expires_at"]) <= int(time.time()):
        return False, "authority_expired"
    if gate["consumption_state"] != AUTHORIZED:
        return False, "authority_consumed"
    expected_scope = scope or op
    if gate["scope"] not in (expected_scope, "recovery", "all"):
        return False, "authority_scope_mismatch"
    expected_from = from_sha or row["candidate_from_sha"]
    expected_to = to_sha or row["candidate_to_sha"]
    if expected_from is None or expected_to is None:
        return False, "authority_candidate_missing"
    if gate["candidate_from_sha"] != expected_from:
        return False, "authority_candidate_mismatch"
    if gate["candidate_to_sha"] != expected_to:
        return False, "authority_candidate_mismatch"
    return True, None


def ready_transition_status(conn: sqlite3.Connection, task_id: str) -> tuple[bool, Optional[str]]:
    """Single fail-closed invariant for entering a claimable READY state."""
    row = conn.execute(
        "SELECT explicit_blocked FROM tasks WHERE id=?", (task_id,)
    ).fetchone()
    if row is None:
        return False, "task_missing"
    if bool(row["explicit_blocked"]):
        return False, "explicit_blocked"
    return authority_status(conn, task_id)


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
    ok, _ = authority_status(conn, task_id)
    if not ok:
        return False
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


_WRAPPER_COMMANDS = frozenset({"env", "nohup", "timeout", "stdbuf", "nice", "setsid"})
_SHELL_WRAPPERS = frozenset({"sh", "bash", "dash", "ksh", "zsh"})
_GIT_INVOCATION = re.compile(r"(?:^|[;&|\n(\s])(?:sudo\s+)?git\s+\S")
_SAFE_GIT_READONLY = re.compile(
    r"\bgit\s+(?:status|log|show|diff|rev-parse|branch|ls-files|cat-file|describe|remote)\b"
)
_GIT_MUTATION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bgit\s+read-tree\b"), "read_tree"),
    (re.compile(r"\bgit\s+update-ref\b"), "update_ref"),
    (re.compile(r"\bgit\s+reset\b"), "reset"),
    (re.compile(r"\bgit\s+(?:checkout|switch)\b"), "checkout_move"),
    (re.compile(r"\bgit\s+rebase\b"), "rebase"),
    (re.compile(r"\bgit\s+pull\b"), "pull"),
    (re.compile(r"\bgit\s+fetch\b"), "fetch_merge"),
    (re.compile(r"\bgit\s+merge\b"), "merge"),
    (re.compile(r"\bgit\s+stash\b"), "stash_lifecycle"),
    (re.compile(r"\bgit\s+restore\b"), "restore"),
    (re.compile(r"\bgit\s+worktree\b"), "rewrite_worktree"),
)


def _peel_command_prefixes(command: str) -> str:
    """Expose the payload behind trivial wrapper prefixes.

    Purely syntactic normalization consulted only by
    :func:`classify_git_mutation`.  Removes leading ``VAR=value`` assignments
    (quoted or bare), ``sudo``, known wrapper programs (``env``, ``nohup``,
    ``timeout``, ``stdbuf``, ``nice``, ``setsid``) and at most one level of
    ``sh -c``-style command-string indirection, so those shapes cannot hide a
    Git invocation from classification.  Deeper nesting is intentionally not
    unwrapped; such commands fall through to the fail-closed classification
    below instead.
    """
    text = str(command or "").strip()
    stripped = text
    for _ in range(16):
        stripped = text.strip()
        if not stripped:
            return ""
        m = re.match(r"sudo\s+", stripped)
        if m:
            text = stripped[m.end():]
            continue
        m = re.match(r"[A-Za-z_][A-Za-z0-9_]*=(\"[^\"]*\"|'[^']*'|\S*)\s*", stripped)
        if m:
            text = stripped[m.end():]
            continue
        parts = stripped.split(None, 1)
        head = parts[0]
        base = head.rsplit("/", 1)[-1].lower()
        rest = parts[1] if len(parts) > 1 else ""
        if base in _WRAPPER_COMMANDS:
            text = rest
            continue
        if base in _SHELL_WRAPPERS:
            m = re.match(r"(?:-{1,2}[A-Za-z0-9]+\s+)*-[A-Za-z]*c[A-Za-z]*\s*", rest)
            if not m:
                # e.g. ``bash build.sh`` — no command string to unwrap.
                return stripped
            payload = rest[m.end():]
            if payload[:1] in ("'", '"'):
                end = payload.find(payload[0], 1)
                text = payload[1:] if end == -1 else payload[1:end]
            else:
                text = payload
            continue
        if base == "git":
            # Absolute/relative path invocation of git itself.
            return "git " + rest
        return stripped
    return stripped


def classify_git_mutation(command: str) -> Optional[str]:
    """Classify Git writes semantically so aliases cannot evade a denylist.

    Threat coverage (prompt_git_bypass): classification anchors on ANY ``git``
    invocation inside the command line, including forms hidden behind leading
    environment assignments (``VAR=1 git ...``), wrapper programs
    (``env``/``nohup``/``timeout``/``stdbuf``/``nice``/``setsid``, optionally
    with ``sudo``), or one level of ``sh -c``-style indirection.  A recognized
    read-only subcommand clears the command; a recognized mutating subcommand
    returns its semantic class; anything else that invokes or mentions
    ``git`` fails closed as ``git_mutation`` — prose that merely references
    git is deliberately treated as suspect rather than allowed silently.
    """
    text = str(command or "").lower()
    peeled = _peel_command_prefixes(text).lower()
    views = (text,) if peeled == text else (text, peeled)
    if not any(_GIT_INVOCATION.search(view) for view in views):
        return None
    for pattern, operation in _GIT_MUTATION_PATTERNS:
        if any(pattern.search(view) for view in views):
            return operation
    if any(_SAFE_GIT_READONLY.search(view) for view in views):
        return None
    return "git_mutation"


def prepare_terminal_mutation(
    conn: sqlite3.Connection, *, task_id: Optional[str], run_id: Optional[int],
    command: str, cwd: str, env_type: str = "local",
) -> Optional[str]:
    """Real terminal preflight for governed worker Git commands.

    Read-only Git commands and ordinary tasks are unchanged: an ordinary
    task (no side-effectful governance operation) passes through without
    opening the gate.  A governed task must have a durable policy, exact
    repository/candidate binding, and a reserved gate before the terminal
    can cross into a Git mutation; missing/non-local context stays
    fail-closed for any classified mutation.
    """
    operation = classify_git_mutation(command)
    if operation is None:
        return None
    if env_type != "local":
        raise MutationDenied("non_local_governed_mutation")
    if not task_id or run_id is None:
        raise MutationDenied("governance_context_missing")
    row = _task_row(conn, task_id)
    if row is None:
        raise MutationDenied("governed_task_missing")
    if not is_side_effectful_operation(row["governance_operation"]):
        # Compatibility contract: ordinary tasks keep their normal Git write
        # workflow.  The terminal gate exists solely for tasks that carry a
        # side-effectful governance operation; it must not deny routine
        # commits/adds/checkouts issued under an ordinary task.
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
    try:
        validate_declared_sha(target, authoritative=True, repo=repo)
    except ValueError as exc:
        raise MutationDenied("mutation_target_sha_invalid") from exc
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


_PIN_LEDGER_NAME = "events.jsonl"


def _event_hash(event: dict[str, Any]) -> str:
    body = {key: value for key, value in event.items() if key != "event_hash"}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _read_pin_ledger(root: Path) -> Optional[tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]]:
    pins = _pins_dir(root)
    if not pins.exists():
        return ([], {})
    if not pins.is_dir():
        return None
    entries = list(pins.iterdir())
    unknown = [entry for entry in entries if entry.name != _PIN_LEDGER_NAME]
    if unknown:
        return None
    ledger = pins / _PIN_LEDGER_NAME
    if not ledger.exists():
        return ([], {})
    events: list[dict[str, Any]] = []
    active: dict[str, dict[str, Any]] = {}
    previous_hash: Optional[str] = None
    try:
        for raw in ledger.read_text(encoding="utf-8").splitlines():
            if not raw.strip():
                return None
            event = json.loads(raw)
            if not isinstance(event, dict):
                return None
            sid = _safe_snapshot_id(event.get("snapshot_id"))
            if event.get("previous_hash") != previous_hash:
                return None
            if event.get("event_hash") != _event_hash(event):
                return None
            if not event.get("event_id") or not event.get("event_type"):
                return None
            kind = event["event_type"]
            if kind in {"PIN_CREATED", "PIN_RENEWED"}:
                if not event.get("reason") or not event.get("owner") or not event.get("reference"):
                    return None
                active[sid] = event
            elif kind == "PIN_RETIRED":
                if sid not in active:
                    return None
                active.pop(sid)
            else:
                return None
            events.append(event)
            previous_hash = event["event_hash"]
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    return events, active


def _append_pin_event(
    root: Path, *, event_type: str, snapshot_id: str, reason: str,
    owner: str, reference: str, expires_at: Optional[int],
    manifest_hash: Optional[str], created_at: Optional[int] = None,
) -> Path:
    base = Path(root).resolve()
    pins = _pins_dir(base)
    pins.mkdir(parents=True, exist_ok=True)
    ledger_state = _read_pin_ledger(base)
    if ledger_state is None:
        raise SnapshotPinError("malformed snapshot pin ledger")
    events, _ = ledger_state
    event: dict[str, Any] = {
        "event_id": secrets.token_hex(16),
        "event_type": event_type,
        "snapshot_id": _safe_snapshot_id(snapshot_id),
        "reason": str(reason),
        "owner": str(owner),
        "reference": str(reference),
        "created_at": int(time.time()) if created_at is None else int(created_at),
        "expires_at": expires_at,
        "manifest_hash": manifest_hash,
        "previous_hash": events[-1]["event_hash"] if events else None,
    }
    event["event_hash"] = _event_hash(event)
    ledger = pins / _PIN_LEDGER_NAME
    try:
        with ledger.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        raise SnapshotPinError("snapshot pin ledger append failed") from exc
    return ledger


def pin_snapshot(root: Path, snapshot_id: str, *, reason: str, owner: str, reference: str,
                 created_at: Optional[int] = None, expires_at: Optional[int] = None,
                 manifest_hash: Optional[str] = None) -> Path:
    sid = _safe_snapshot_id(snapshot_id)
    base = Path(root).resolve()
    target = (base / sid).resolve()
    if target.parent != base or not target.is_dir():
        raise SnapshotPinError("snapshot identity does not resolve beneath snapshot root")
    if not reason or not owner or not reference:
        raise SnapshotPinError("pin reason, owner, and reference are required")
    return _append_pin_event(
        base, event_type="PIN_CREATED", snapshot_id=sid, reason=reason,
        owner=owner, reference=reference, expires_at=expires_at,
        manifest_hash=manifest_hash, created_at=created_at,
    )


def pinned_snapshot_ids(root: Path) -> Optional[set[str]]:
    """Return active pins; None means malformed pin state and prune must stop."""
    state = _read_pin_ledger(Path(root).resolve())
    if state is None:
        return None
    _, active_events = state
    active: set[str] = set()
    now = int(time.time())
    for sid, event in active_events.items():
        expiry = event.get("expires_at")
        if expiry is None or int(expiry) > now:
            active.add(sid)
    return active


def retire_snapshot_pin(root: Path, snapshot_id: str, *, reason: str) -> None:
    sid = _safe_snapshot_id(snapshot_id)
    state = _read_pin_ledger(Path(root).resolve())
    if state is None:
        raise SnapshotPinError("malformed snapshot pin ledger")
    _, active = state
    data = active.get(sid)
    if data is None:
        raise SnapshotPinError("snapshot pin not found")
    _append_pin_event(
        Path(root), event_type="PIN_RETIRED", snapshot_id=sid, reason=reason,
        owner=str(data["owner"]), reference=str(data["reference"]),
        expires_at=data.get("expires_at"), manifest_hash=data.get("manifest_hash"),
    )
