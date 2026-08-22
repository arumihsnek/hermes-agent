"""Durable, scope-bound approvals for protected instruction-file writes.

Protected instruction files are intentionally not covered by the generic command
allowlist: a broad pattern such as ``protected_instruction_file`` would turn a
single approval into a prompt-injection persistence primitive.  This module
provides the narrow alternative used by the file tools and by trusted operator
control-plane adapters:

* approval scope includes the exact task, canonical target paths, operation, and
  proposed-change digest;
* approvals are single-use and can optionally be bound to the current file
  revision;
* grants and outcomes are persisted in an application-owned, mode-0600 JSON
  ledger so a retry can consume an earlier operator decision; and
* malformed or unavailable state fails closed rather than silently approving.

This is deliberately not exposed as a model tool.  A trusted operator/control
plane must call :func:`grant_protected_instruction_write` after recording the
human's explicit direction.  The write path consumes the matching grant before
applying the mutation.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterable

_LOGGER = __import__("logging").getLogger(__name__)
_SCHEMA_VERSION = 1
_LEDGER_FILENAME = "protected-write-approvals.json"
_LOCK_FILENAME = "protected-write-approvals.lock"
_DEFAULT_TTL_SECONDS = 15 * 60
_MAX_TTL_SECONDS = 24 * 60 * 60
_RETENTION_SECONDS = 30 * 24 * 60 * 60
_LOCAL_LOCK = threading.RLock()


class ProtectedWriteApprovalStoreError(RuntimeError):
    """Raised when the durable approval ledger cannot be trusted."""


def _approval_home() -> Path:
    """Return the active profile home without importing file-tools."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        return Path(os.path.expanduser(os.getenv("HERMES_HOME", "~/.hermes")))


def _ledger_path() -> Path:
    return _approval_home() / _LEDGER_FILENAME


def _lock_path() -> Path:
    return _approval_home() / _LOCK_FILENAME


def _canonical_paths(paths: Iterable[str]) -> tuple[str, ...]:
    values = {
        os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))
        for path in paths
        if str(path).strip()
    }
    if not values:
        raise ValueError("protected-write approval requires at least one target path")
    return tuple(sorted(values))


def protected_instruction_intent_digest(
    *, operation: str, paths: Iterable[str], intent: Any
) -> str:
    """Return the stable digest used to bind an approval to one proposed edit.

    ``intent`` should contain the complete proposed operation (file content for
    ``write``; old/new strings and mode for ``replace``; raw V4A patch for
    ``patch``).  It is serialized canonically so callers can calculate the same
    scope before and during the tool invocation.
    """
    if operation not in {"write", "patch", "replace"}:
        raise ValueError(f"unsupported protected-write operation: {operation!r}")
    payload = {
        "operation": operation,
        "paths": list(_canonical_paths(paths)),
        "intent": intent,
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_digest(value: str) -> str:
    value = str(value or "").strip().lower()
    if len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
        raise ValueError("protected-write intent_digest must be a SHA-256 hex digest")
    return value


def _validate_scope(*, task_id: str, paths: Iterable[str], operation: str, intent_digest: str) -> tuple[str, ...]:
    task_id = str(task_id or "").strip()
    if not task_id:
        raise ValueError("protected-write approval requires a task_id")
    if operation not in {"write", "patch", "replace"}:
        raise ValueError(f"unsupported protected-write operation: {operation!r}")
    return _canonical_paths(paths)


def _load_records() -> list[dict[str, Any]]:
    path = _ledger_path()
    try:
        with path.open("r", encoding="utf-8") as handle:
            document = json.load(handle)
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as exc:
        raise ProtectedWriteApprovalStoreError(
            f"protected-write approval ledger is unreadable: {path}"
        ) from exc
    if not isinstance(document, dict) or document.get("version") != _SCHEMA_VERSION:
        raise ProtectedWriteApprovalStoreError(
            f"protected-write approval ledger has unsupported format: {path}"
        )
    records = document.get("approvals")
    if not isinstance(records, list) or any(not isinstance(record, dict) for record in records):
        raise ProtectedWriteApprovalStoreError(
            f"protected-write approval ledger has invalid records: {path}"
        )
    try:
        for record in records:
            _validate_record(record)
    except (TypeError, ValueError, KeyError) as exc:
        raise ProtectedWriteApprovalStoreError(
            f"protected-write approval ledger has invalid records: {path}"
        ) from exc
    return list(records)


def _validate_record(record: dict[str, Any]) -> None:
    """Validate the persisted record shape before any approval decision.

    The ledger is a security boundary.  Shallow JSON validation is not enough:
    a hand-edited record with ``uses_remaining=true`` (which compares equal to
    integer ``1`` in Python), an invalid digest, or a non-finite expiry must
    fail closed rather than being interpreted as an active grant.
    """
    required_strings = ("approval_id", "task_id", "operation", "actor", "status")
    for field in required_strings:
        value = record[field]
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"invalid protected-write approval field: {field}")
    if record["operation"] not in {"write", "patch", "replace"}:
        raise ValueError("invalid protected-write approval operation")
    if record["status"] not in {"active", "consumed", "expired", "revoked"}:
        raise ValueError("invalid protected-write approval status")

    paths = record["paths"]
    if not isinstance(paths, list) or not paths or any(
        not isinstance(value, str) or not value.strip() for value in paths
    ):
        raise ValueError("invalid protected-write approval paths")
    if paths != list(_canonical_paths(paths)):
        raise ValueError("protected-write approval paths are not canonical")

    _validate_digest(record["intent_digest"])
    revision_digest = record.get("revision_digest")
    if revision_digest is not None:
        _validate_digest(revision_digest)

    for field in ("created_at", "expires_at"):
        value = record[field]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"invalid protected-write approval timestamp: {field}")
        if not math.isfinite(float(value)):
            raise ValueError(f"invalid protected-write approval timestamp: {field}")
    uses_remaining = record["uses_remaining"]
    if type(uses_remaining) is not int or uses_remaining not in {0, 1}:
        raise ValueError("invalid protected-write approval use count")


def _write_records(records: list[dict[str, Any]]) -> None:
    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(
                {"version": _SCHEMA_VERSION, "approvals": records},
                handle,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            _LOGGER.debug("could not fsync approval ledger directory", exc_info=True)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


@contextlib.contextmanager
def _ledger_lock():
    """Serialize ledger updates in-process and across worker processes."""
    with _LOCAL_LOCK:
        lock_path = _lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as handle:
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError):
                # The process-local lock still prevents races on platforms
                # without advisory file locking.  Do not reject a safe grant.
                pass
            try:
                yield
            finally:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except (ImportError, OSError):
                    pass


def _active(record: dict[str, Any], now: float) -> bool:
    expires_at = record.get("expires_at")
    if (
        isinstance(expires_at, bool)
        or not isinstance(expires_at, (int, float))
        or not math.isfinite(expires_at)
    ):
        return False
    return (
        record.get("status") == "active"
        and expires_at > now
        and type(record.get("uses_remaining")) is int
        and record.get("uses_remaining") == 1
    )


def grant_protected_instruction_write(
    *,
    task_id: str,
    paths: Iterable[str],
    operation: str,
    intent_digest: str,
    actor: str,
    revision_digest: str | None = None,
    ttl_seconds: int = _DEFAULT_TTL_SECONDS,
) -> str:
    """Persist one explicit operator grant and return its audit id.

    The grant is never a general allowlist entry.  It can only authorize one
    exact task/path/operation/intent tuple and is consumed once by the file
    tools.  ``revision_digest`` optionally prevents applying the approved edit
    after the source file changed.
    """
    scope_paths = _validate_scope(
        task_id=task_id, paths=paths, operation=operation, intent_digest=intent_digest
    )
    digest = _validate_digest(intent_digest)
    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("protected-write approval requires an actor")
    if not isinstance(ttl_seconds, (int, float)) or not 0 < ttl_seconds <= _MAX_TTL_SECONDS:
        raise ValueError(f"ttl_seconds must be between 1 and {_MAX_TTL_SECONDS}")
    if revision_digest is not None:
        revision_digest = _validate_digest(revision_digest)

    now = time.time()
    record = {
        "approval_id": secrets.token_urlsafe(24),
        "task_id": str(task_id),
        "paths": list(scope_paths),
        "operation": operation,
        "intent_digest": digest,
        "revision_digest": revision_digest,
        "actor": actor,
        "created_at": now,
        "expires_at": now + float(ttl_seconds),
        "status": "active",
        "uses_remaining": 1,
    }
    with _ledger_lock():
        records = _load_records()
        records.append(record)
        _write_records(records)
    return str(record["approval_id"])


def consume_protected_instruction_write(
    *,
    task_id: str,
    paths: Iterable[str],
    operation: str,
    intent_digest: str,
    revision_digest: str | None = None,
    approval_id: str | None = None,
    consumed_by: str = "file-tools",
) -> bool:
    """Consume one matching grant, returning ``False`` on every mismatch.

    A mismatch, expired grant, malformed store, or unavailable store never
    authorizes a write.  Matching grants are marked ``consumed`` before the
    caller mutates the file, making retries and concurrent calls single-use.
    """
    scope_paths = _validate_scope(
        task_id=task_id, paths=paths, operation=operation, intent_digest=intent_digest
    )
    digest = _validate_digest(intent_digest)
    if revision_digest is not None:
        revision_digest = _validate_digest(revision_digest)
    consumer = str(consumed_by or "").strip()
    if not consumer:
        raise ValueError("consumed_by must not be empty")
    now = time.time()
    with _ledger_lock():
        records = _load_records()
        changed = False
        matched = False
        for record in records:
            if record.get("status") == "active" and not _active(record, now):
                record["status"] = "expired"
                record["expired_at"] = now
                changed = True
            if matched or not _active(record, now):
                continue
            if approval_id is not None and record.get("approval_id") != approval_id:
                continue
            if (
                record.get("task_id") != str(task_id)
                or tuple(record.get("paths", ())) != scope_paths
                or record.get("operation") != operation
                or record.get("intent_digest") != digest
            ):
                continue
            bound_revision = record.get("revision_digest")
            if bound_revision is not None and bound_revision != revision_digest:
                continue
            record["status"] = "consumed"
            record["uses_remaining"] = 0
            record["consumed_at"] = now
            record["consumed_by"] = consumer
            changed = True
            matched = True
        if changed:
            _write_records(records)
        return matched


def revoke_protected_instruction_write(approval_id: str, *, actor: str) -> bool:
    """Revoke an unused grant and retain the audit record."""
    approval_id = str(approval_id or "").strip()
    actor = str(actor or "").strip()
    if not approval_id or not actor:
        raise ValueError("approval_id and actor are required for revocation")
    now = time.time()
    with _ledger_lock():
        records = _load_records()
        for record in records:
            if record.get("approval_id") == approval_id and record.get("status") == "active":
                record["status"] = "revoked"
                record["revoked_at"] = now
                record["revoked_by"] = actor
                _write_records(records)
                return True
    return False


def list_protected_instruction_approvals() -> list[dict[str, Any]]:
    """Return a copy of the durable ledger for operator audit tooling."""
    with _ledger_lock():
        records = _load_records()
    return [dict(record) for record in records]
