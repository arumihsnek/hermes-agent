"""Shared helpers for the human-gate-preflight regression suite.

Merged from ``_hgp_common.py`` (workspace t_f28c13a0).  The module under test
lives in the installed ``hermes_cli`` package; these constants and
factories are shared across the regression and real-system test modules.
"""

from __future__ import annotations

from pathlib import Path

from hermes_cli import human_gate_preflight as hgp

# Real SHAs from the Phase-S incident (t_e26a428c handoff).
CONN = "167512d6e68cfd8d64cf9249289a8f96390773aa"
RUNTIME = "4b9728c2b68ccd5bf79dacc1297b2251f6377ac"
OLD_CONN = "9a8410b4e883e27a4e0572951ee00f9faf4f3d19"
NOW = 1787450000


def make_state(repo="wt", sha=CONN, refs=("beta/board-management",),
               modified=(), untracked=(), committer_time=1787440000):
    """Synthesize a collect_git_state-shaped mapping."""
    return {
        "repo_path": repo,
        "head_sha": sha,
        "head_committer_time": committer_time,
        "head_subject": "candidate commit",
        "head_refs": list(refs),
        "on_branch": bool(refs),
        "modified": list(modified),
        "untracked": list(untracked),
        "clean": not modified and not untracked,
    }
