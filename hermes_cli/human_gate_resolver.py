"""Fail-closed, one-shot resolution of a verified human-gate decision."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_db
from hermes_cli.human_gate_registry import GateEntry
from hermes_cli.human_principal import HumanPrincipalBinding, verify_binding


@dataclass(frozen=True)
class HumanGateReceipt:
    binding_id: int
    comment_id: int
    task_id: str
    board: str
    receipt_id: str
    consumed_at: int


def write_receipt_marker(receipt: HumanGateReceipt, marker_dir: Path) -> Path:
    """Create a non-secret, exclusive receipt marker without overwriting.

    The database receipt remains authoritative.  This marker is only a
    cross-process side-effect guard for a later activation executor, so a
    duplicate call raises ``FileExistsError`` and never replaces evidence.
    """
    if receipt is None:
        raise ValueError("receipt is required")
    marker_dir = Path(marker_dir)
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker_path = marker_dir / f"{receipt.receipt_id}.auth.json"
    payload = json.dumps(
        {
            "binding_id": receipt.binding_id,
            "comment_id": receipt.comment_id,
            "consumed_at": receipt.consumed_at,
            "receipt_id": receipt.receipt_id,
            "task_id": receipt.task_id,
            "board": receipt.board,
        },
        sort_keys=True,
    ).encode("utf-8")
    fd = os.open(
        marker_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600,
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        if fd != -1:
            os.close(fd)
        try:
            marker_path.unlink()
        except OSError:
            pass
        raise
    return marker_path


def _row_matches_gate(row, gate: GateEntry) -> bool:
    return all(
        row[name] == getattr(gate, name)
        for name in (
            "task_id", "board", "nonce", "candidate_sha", "manifest_sha",
            "wheel_sha", "package",
        )
    )


def consume_human_gate_binding(
    conn,
    *,
    gate: GateEntry,
    secret: bytes,
    now: Optional[int] = None,
) -> Optional[HumanGateReceipt]:
    """Atomically reserve the earliest valid YES binding exactly once.

    The caller owns the canonical board connection.  In production it must be
    opened with ``kanban_db.connect(board=gate.board)``; this function never
    filters ``task_comments`` by a nonexistent board column.
    """
    if not secret:
        return None
    now = int(time.time()) if now is None else int(now)
    if now >= gate.window_end or now < gate.window_start:
        return None

    with kanban_db.write_txn(conn):
        rows = conn.execute(
            """
            SELECT b.*, c.author, c.body, c.created_at AS comment_created_at
            FROM human_gate_bindings AS b
            JOIN task_comments AS c ON c.id = b.comment_id
            WHERE b.task_id = ? AND b.consumed_at IS NULL
            ORDER BY c.created_at ASC, c.id ASC
            """,
            (gate.task_id,),
        ).fetchall()
        for row in rows:
            if not _row_matches_gate(row, gate):
                continue
            if row["author"] != "user" or row["body"].strip() != "YES":
                continue
            comment_created_at = int(row["comment_created_at"])
            issued_at = int(row["issued_at"])
            expires_at = int(row["expires_at"])
            if not (
                gate.window_start <= comment_created_at < gate.window_end
                and issued_at <= comment_created_at < expires_at
                and expires_at <= gate.window_end
            ):
                continue
            binding = HumanPrincipalBinding(
                principal=row["principal"],
                session_id=row["session_id"],
                nonce=row["nonce"],
                issued_at=issued_at,
                expires_at=expires_at,
                signature=row["signature"],
            )
            if not verify_binding(
                binding,
                secret=secret,
                session_id=row["session_id"],
                now=now,
            ):
                continue
            receipt_id = f"human-gate-{gate.task_id}-{int(row['id'])}"
            updated = conn.execute(
                """
                UPDATE human_gate_bindings
                SET consumed_at = ?, receipt_id = ?
                WHERE id = ? AND consumed_at IS NULL
                """,
                (now, receipt_id, int(row["id"])),
            )
            if updated.rowcount != 1:
                continue
            kanban_db._append_event(
                conn,
                gate.task_id,
                "human_gate_binding_consumed",
                {"binding_id": int(row["id"]), "comment_id": int(row["comment_id"])},
            )
            return HumanGateReceipt(
                binding_id=int(row["id"]),
                comment_id=int(row["comment_id"]),
                task_id=gate.task_id,
                board=gate.board,
                receipt_id=receipt_id,
                consumed_at=now,
            )
    return None


def consume_human_gate_binding_for_board(
    *,
    gate: GateEntry,
    secret: bytes,
    now: Optional[int] = None,
) -> Optional[HumanGateReceipt]:
    """Resolve against the canonical DB selected by the reviewed board slug."""
    with kanban_db.connect_closing(board=gate.board) as conn:
        return consume_human_gate_binding(
            conn, gate=gate, secret=secret, now=now,
        )
