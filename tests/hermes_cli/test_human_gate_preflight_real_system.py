"""End-to-end preflight runs against the REAL live system state (read-only).

Adapted from workspace t_f28c13a0/test_real_system.py.  Exercises the
``collect_*`` collectors against live git/proc/ss state and asserts the
Phase-S incident's known discrepancies are detected and reported
fail-closed.

This class is gated by ``REAL_SYSTEM_AVAILABLE``: it runs on the on-host
Phase-S candidate machine (where the live surface, pids, repos, and
artifact paths exist) and is auto-skipped off-host where those paths are
absent, so CI off-host skips it without any marker-registration edit.
Per acceptance criteria for t_7d315e07 it MUST run and pass on-host.
"""

from __future__ import annotations

import os
import subprocess
import unittest

from ._hgp_common import hgp


def _git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args],
                          capture_output=True, text=True, check=True)


# On-host Phase-S candidate presence probe: the runtime repo, connector
# worktree, live surface, and the two artifact files the preflight reads.
_REAL_RUNTIME = "/home/ubuntu/hermes-agent"
_REAL_BETA = ("/home/ubuntu/code/hermes-chatgpt-mcp/"
              ".worktrees/hermes-chatgpt-mcp-beta")
_REAL_SURFACE_PORT = 8789
_REAL_PID = 2782849
_REAL_MANIFEST = ("/home/ubuntu/.hermes/kanban/boards/hermes-chatgpt-mcp/"
                  "attachments/t_55a73277/clean-build-manifest_1.json")
_REAL_ROLLBACK = ("/home/ubuntu/.hermes/kanban/boards/hermes-chatgpt-mcp/"
                  "workspaces/t_f28c13a0/rollback-record.json")


def _real_system_present() -> bool:
    """True only on the on-host Phase-S candidate machine."""
    if not (os.path.isdir(_REAL_RUNTIME) and os.path.isdir(_REAL_BETA)
            and os.path.exists(_REAL_MANIFEST) and os.path.exists(_REAL_ROLLBACK)):
        return False
    if not os.path.exists(f"/proc/{_REAL_PID}"):
        return False
    # confirm the declared port is actually listening here
    try:
        out = subprocess.run(["ss", "-ltn"], capture_output=True, text=True,
                             timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return f":{_REAL_SURFACE_PORT}" in out.stdout


REAL_SYSTEM_AVAILABLE = _real_system_present()


@unittest.skipUnless(REAL_SYSTEM_AVAILABLE,
                     "real-system integration requires the on-host Phase-S "
                     "candidate surface/repos/artifacts")
class TestRealSystemPreflight(unittest.TestCase):
    """Exercises collect_* against real git/proc/ss; asserts the incident's
    known discrepancies are detected and reported fail-closed."""

    @classmethod
    def setUpClass(cls):
        beta = _REAL_BETA
        runtime = _REAL_RUNTIME
        manifest = _REAL_MANIFEST
        rollback = _REAL_ROLLBACK
        cls.cfg = {
            "gate_task_id": "t_e26a428c",
            "expected_authorization_scope": "traffic_switch_once",
            "connector": {
                "repo": "/home/ubuntu/code/hermes-chatgpt-mcp",
                "worktree": beta,
                "generated_untracked_allowlist": ["hermes_chatgpt_mcp.egg-info"],
            },
            "runtime": {
                "repo": runtime,
                "generated_untracked_allowlist": [],
                "bound_process_pids": [1255451],
            },
            "live": {
                "host": "127.0.0.1", "port": 8789, "surface": "beta",
                "pid": 2782849,
                "venv_site_packages":
                    "/opt/venvs/hermes-chatgpt-mcp/lib/python3.11/site-packages",
                "package": "hermes_chatgpt_mcp",
            },
            "kanban_db_path": "/home/ubuntu/.hermes/kanban.db",
            "clean_build_manifest_path": manifest,
            "rollback_record_path": rollback,
            "residual_risks": [
                "legacy workers may exit without kanban_complete "
                "(controller recovery mitigates)",
                "gateway host predates candidate commits until reload card runs",
            ],
        }
        cls.report = hgp.run_preflight(cls.cfg)

    def test_report_shape(self):
        self.assertEqual(self.report["schema_version"],
                         "phase-s.human-gate-preflight.v1")
        self.assertIn(self.report["decision"],
                      ("AUTHORIZED_FOR_HUMAN_REVIEW", "FAIL_CLOSED"))
        self.assertEqual(len(self.report["checks"]) >= 12, True)

    def test_candidate_identity_is_the_live_bits(self):
        conn = self.report["candidate"]["connector"]
        self.assertTrue(conn["head_sha"].startswith("167512d"))
        self.assertEqual(conn["head_subject"],
                         "dispatch: fail closed for archived/superseded "
                         "parents; delegate to canonical gate")

    def test_incident_discrepancies_detected_fail_closed(self):
        self.assertEqual(self.report["decision"], "FAIL_CLOSED")
        failed_ids = {c["check_id"] for c in self.report["failed_checks"]}
        # discrepancy: clean-build manifest pins 9a8410b4 + no runtime SHA
        self.assertIn("clean_build_bound_to_candidate", failed_ids)
        # new finding: gateway host predates all candidate commits
        self.assertTrue(any(i.startswith("runtime_plane_fresh::") for i in failed_ids),
                        failed_ids)
        # rollback record not yet re-bound to 167512d
        self.assertIn("rollback_bound_to_candidate", failed_ids)

    def test_healthy_dimensions_pass_even_in_fail_closed_report(self):
        by_id = {c["check_id"]: c for c in self.report["checks"]}
        self.assertEqual(by_id["port_plan_matches_live"]["status"], "PASS")
        self.assertEqual(by_id["live_bits_match_candidate"]["status"], "PASS")
        self.assertEqual(by_id["live_single_listener"]["status"], "PASS")
        self.assertEqual(by_id["tree_clean::hermes-chatgpt-mcp-beta"]["status"],
                         "PASS")


if __name__ == "__main__":
    unittest.main()
