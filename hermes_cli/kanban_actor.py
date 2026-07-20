"""Task-scoped actor authorization for kanban DB mutations.

Every process that mutates kanban state has an actor context derived from
environment variables the dispatcher sets (``HERMES_KANBAN_TASK``,
``HERMES_PROFILE``, ``HERMES_KANBAN_RUN_ID``).  This module provides:

- ``ActorContext`` — identity + scope dataclass.
- ``resolve_actor_context()`` — build from current env (cached).
- ``authorize_operation()`` — raise if the actor cannot perform a given
  lifecycle operation on a given task.
- ``guard_board_isolation()`` — raise if the resolved board DB is not
  inside the process's ``HERMES_HOME``/kanban directory when
  ``HERMES_KANBAN_TEST`` is set.
- ``actor_event_payload()`` — provenance dict for event appending.

Scope rules
-----------

* ``worker`` — ``HERMES_KANBAN_TASK`` is set.  The actor may only
  operate on its own task (heartbeat, comment, complete, block) and
  create/link child tasks under it.
* ``coordinator`` — no ``HERMES_KANBAN_TASK`` (CLI, orchestrator
  profile) or ``HERMES_KANBAN_SCOPE=coordinator``.  Full mutation
  access to every task on the board.
* ``reconciler`` — ``HERMES_KANBAN_SCOPE=reconciler`` or
  ``HERMES_KANBAN_SCOPE=coordinator,reconciler``.  Like coordinator but
  also permits repair / backfill operations.

No actor may mutate a board whose resolved DB path falls outside the
actor's ``HERMES_HOME`` / kanban directory when the test-mode sentinel
``HERMES_KANBAN_TEST`` is set — this is the fail-closed invariant that
prevents live-board pollution.
"""

from __future__ import annotations

import dataclasses
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------

SCOPE_WORKER = "worker"
SCOPE_COORDINATOR = "coordinator"
SCOPE_RECONCILER = "reconciler"

# Operations a worker may perform on its OWN task
WORKER_SELF_OPS = frozenset({
    "complete",
    "block",
    "comment",
    "heartbeat",
    "create_child",
    "link_child",
})

# Operations that are never available to a worker, regardless of which task
COORDINATOR_OPS = frozenset({
    "archive",
    "unlink",
    "assign",
    "reclaim",
    "unblock",
    "force_complete",
    "force_block",
})

# ---------------------------------------------------------------------------
# Cached actor context (module-level 1-per-process)
# ---------------------------------------------------------------------------

_ACTOR_CONTEXT: Optional[ActorContext] = None


# ---------------------------------------------------------------------------
# ActorContext
# ---------------------------------------------------------------------------

@dataclasses.dataclass(frozen=True)
class ActorContext:
    """Identity and capability scope for the current process."""

    profile: Optional[str] = None
    task_id: Optional[str] = None
    run_id: Optional[int] = None
    scope: str = SCOPE_COORDINATOR
    claim_lock: Optional[str] = None
    hermes_home: Optional[str] = None

    # -- convenience predicates -------------------------------------------

    def is_worker(self) -> bool:
        return self.scope == SCOPE_WORKER and self.task_id is not None

    def is_coordinator(self) -> bool:
        return self.scope in (SCOPE_COORDINATOR, SCOPE_RECONCILER)

    def is_reconciler(self) -> bool:
        return self.scope == SCOPE_RECONCILER

    def owns_task(self, task_id: str) -> bool:
        return self.task_id == task_id

    def can_perform_op(self, op: str) -> bool:
        """Return True if this actor may do *op* (on any task)."""
        if self.is_reconciler():
            return True
        if self.is_coordinator():
            # Coordinators can do everything except reconciler-specific ops
            return True
        if self.is_worker():
            return op in WORKER_SELF_OPS
        return False


# ---------------------------------------------------------------------------
# Resolve actor context from environment
# ---------------------------------------------------------------------------

def resolve_actor_context() -> ActorContext:
    """Build (and cache) the current process's ActorContext from env vars.

    Called on every authorization check; the result is cached once
    because env vars are immutable for the process lifetime.
    """
    global _ACTOR_CONTEXT
    if _ACTOR_CONTEXT is not None:
        return _ACTOR_CONTEXT

    profile = os.environ.get("HERMES_PROFILE") or None
    task_id = os.environ.get("HERMES_KANBAN_TASK") or None
    raw_run = os.environ.get("HERMES_KANBAN_RUN_ID")
    run_id = int(raw_run) if (raw_run and raw_run.strip().isdigit()) else None
    claim_lock = os.environ.get("HERMES_KANBAN_CLAIM_LOCK") or None
    hermes_home = os.environ.get("HERMES_HOME") or None

    # Scope resolution priority:
    # 1. Explicit HERMES_KANBAN_SCOPE env var
    # 2. No task_id → coordinator (CLI, orchestrator, test)
    # 3. task_id set → worker
    explicit_scope = (os.environ.get("HERMES_KANBAN_SCOPE") or "").strip().lower()
    if explicit_scope in (SCOPE_COORDINATOR, SCOPE_RECONCILER):
        scope = explicit_scope
    elif task_id:
        scope = SCOPE_WORKER
    else:
        scope = SCOPE_COORDINATOR

    _ACTOR_CONTEXT = ActorContext(
        profile=profile,
        task_id=task_id,
        run_id=run_id,
        scope=scope,
        claim_lock=claim_lock,
        hermes_home=hermes_home,
    )
    return _ACTOR_CONTEXT


def reset_actor_cache() -> None:
    """Clear the cached actor context (for tests that mutate env)."""
    global _ACTOR_CONTEXT
    _ACTOR_CONTEXT = None


# ---------------------------------------------------------------------------
# Event provenance
# ---------------------------------------------------------------------------

def actor_event_payload() -> dict:
    """Return a dict of actor provenance fields for event payloads."""
    ctx = resolve_actor_context()
    return {
        "actor_profile": ctx.profile,
        "actor_task_id": ctx.task_id,
        "actor_scope": ctx.scope,
    }


# ---------------------------------------------------------------------------
# Authorization checks
# ---------------------------------------------------------------------------

class ActorAuthorizationError(Exception):
    """Raised when an actor attempts an unauthorized mutation."""


def authorize_operation(task_id: str, operation: str) -> None:
    """Raise ``ActorAuthorizationError`` if the current actor cannot
    perform ``operation`` on the given ``task_id``.

    Parameters
    ----------
    task_id
        The task being mutated.
    operation
        One of ``"complete"``, ``"block"``, ``"comment"``, ``"heartbeat"``,
        ``"archive"``, ``"unlink"``, ``"assign"``, ``"reclaim"``,
        ``"unblock"``, or ``"force_complete"`` / ``"force_block"``.

    Raises
    ------
    ActorAuthorizationError
        If the actor lacks the capability or if a worker targets a task
        that is not its own.
    """
    ctx = resolve_actor_context()

    if ctx.is_coordinator() or ctx.is_reconciler():
        return  # Full access

    if not ctx.is_worker():
        raise ActorAuthorizationError(
            f"no actor context; refusing operation {operation!r} "
            f"on task {task_id}"
        )

    # Worker mode — restricted to own task + lifecycle ops
    if not ctx.owns_task(task_id):
        raise ActorAuthorizationError(
            f"worker scoped to task {ctx.task_id} cannot perform "
            f"{operation!r} on task {task_id}"
        )

    if operation not in WORKER_SELF_OPS:
        raise ActorAuthorizationError(
            f"worker (task {ctx.task_id}) cannot perform coordinator "
            f"operation {operation!r}"
        )


def authorize_create_child(parent_task_id: str) -> None:
    """Check that a worker may create a child under ``parent_task_id``.

    Workers may only create child tasks under their own assigned task.
    Coordinators/reconcilers may create children under any parent.
    """
    ctx = resolve_actor_context()

    if ctx.is_coordinator() or ctx.is_reconciler():
        return

    if not ctx.is_worker():
        raise ActorAuthorizationError(
            "no actor context; refusing to create child task"
        )

    if not ctx.owns_task(parent_task_id):
        raise ActorAuthorizationError(
            f"worker scoped to task {ctx.task_id} cannot create a child "
            f"under task {parent_task_id}"
        )


# ---------------------------------------------------------------------------
# Board isolation guard (test-mode sentinel)
# ---------------------------------------------------------------------------

class BoardIsolationError(Exception):
    """Raised when test-mode code tries to mutate a non-isolated board."""


_isolation_guard_ran: bool = False
_isolation_pass: bool = False


def reset_isolation_guard() -> None:
    """Clear the isolation guard cache (for tests)."""
    global _isolation_guard_ran, _isolation_pass
    _isolation_guard_ran = False
    _isolation_pass = False


def guard_board_isolation() -> None:
    """Raise ``BoardIsolationError`` when the resolved board DB is not
    inside the process's ``HERMES_HOME`` and the test-mode sentinel
    ``HERMES_KANBAN_TEST`` is set.

    Fails closed: if the DB path is outside HERMES_HOME but the sentinel
    is active, the mutation is unconditionally refused.
    """
    global _isolation_guard_ran, _isolation_pass

    # Skip if already resolved for this process lifetime
    if _isolation_guard_ran:
        if not _isolation_pass:
            raise BoardIsolationError(
                "board isolation guard was already tripped"
            )
        return

    test_sentinel = os.environ.get("HERMES_KANBAN_TEST")
    if not test_sentinel:
        # Not test mode — isolation is not enforced.
        _isolation_guard_ran = True
        _isolation_pass = True
        return

    # Test mode: verify the resolved DB path is inside HERMES_HOME
    from hermes_cli.kanban_db import kanban_db_path  # late import to avoid cycle
    db_path = str(Path(kanban_db_path()).resolve())

    hermes_home = os.environ.get("HERMES_HOME", "")
    if not hermes_home:
        _isolation_guard_ran = True
        _isolation_pass = False
        raise BoardIsolationError(
            "HERMES_KANBAN_TEST=1 but HERMES_HOME is not set; "
            "cannot determine isolated board path"
        )

    hermes_home_resolved = str(Path(hermes_home).resolve())
    if not db_path.startswith(hermes_home_resolved):
        _isolation_guard_ran = True
        _isolation_pass = False
        raise BoardIsolationError(
            f"board DB path {db_path} is not under HERMES_HOME "
            f"{hermes_home_resolved}; refusing mutation in test mode"
        )

    _isolation_guard_ran = True
    _isolation_pass = True
