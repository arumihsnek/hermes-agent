"""Reviewed, typed metadata for human-gate issuer targets.

The registry is deliberately separate from task text.  Task bodies and
comment authors are untrusted input and can never supply a nonce or release
binding.  Adding an entry requires a new reviewed candidate.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class GateEntry:
    task_id: str
    nonce: str
    board: str
    candidate_sha: str
    manifest_sha: str
    wheel_sha: str
    package: str
    window_start: int
    window_end: int


GATE_REGISTRY: dict[str, GateEntry] = {
    "t_d0f4f67e": GateEntry(
        task_id="t_d0f4f67e",
        nonce="mcp-manage-write-g4-t_0a6b1b7f-20260826T1535Z-",
        board="hermes-chatgpt-mcp",
        candidate_sha="99128e67d75502bcd4a375c856b47c969dfafc28",
        manifest_sha="67404b12359cd65bd05fe7b940391015aa4b8d4e",
        wheel_sha="636302937e454ff636f96dfe42166d16e1b31cd60fb21c440bd1d457db28e1c3",
        package="hermes_chatgpt_mcp",
        window_start=1787758500,
        window_end=1787844900,
    ),
}


def get_gate(task_id: str) -> Optional[GateEntry]:
    """Return reviewed metadata for ``task_id`` or fail closed."""
    return GATE_REGISTRY.get(task_id)
