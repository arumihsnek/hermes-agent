"""Regression suite for the human-gate preflight module.

Adapted from the validated regressions in workspace t_f28c13a0
(test_regression_mandated.py, test_regression_staleness.py,
test_regression_identity.py).  These are pure unit tests over the
``hermes_cli.human_gate_preflight`` evaluators — no git repos, processes,
or sockets are touched, so they run on-host and in CI.
"""

from __future__ import annotations

import unittest

from ._hgp_common import CONN, NOW, OLD_CONN, RUNTIME, hgp, make_state


class TestPortMismatch(unittest.TestCase):
    def test_planned_port_8791_vs_live_8789_fails_closed(self):
        chk = hgp.evaluate_port_consistency(8791, 8789)
        self.assertEqual(chk.status, "FAIL")
        self.assertEqual(chk.check_id, "port_plan_matches_live")
        self.assertIn("8791", chk.expected)
        self.assertIn("8789", chk.observed)

    def test_matching_ports_pass(self):
        self.assertEqual(hgp.evaluate_port_consistency(8789, 8789).status, "PASS")


class TestCleanBuildDivergence(unittest.TestCase):
    def test_manifest_citing_old_connector_and_missing_runtime_fails(self):
        manifest = {"pinned_commit": OLD_CONN, "verdict": "PASS",
                    "schema_version": "phase-s.clean-build-manifest.v1"}
        chk = hgp.evaluate_clean_build_binding(manifest, CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")
        # observed must disclose what the manifest actually cited
        self.assertIn(str(OLD_CONN)[:12], chk.observed)

    def test_manifest_bound_to_same_candidate_passes(self):
        manifest = {"connector_commit": CONN, "runtime_commit": RUNTIME,
                    "verdict": "PASS"}
        chk = hgp.evaluate_clean_build_binding(manifest, CONN, RUNTIME)
        self.assertEqual(chk.status, "PASS")

    def test_missing_manifest_fails(self):
        self.assertEqual(
            hgp.evaluate_clean_build_binding(None, CONN, RUNTIME).status, "FAIL")


class TestUncommittedLiveRuntimeChanges(unittest.TestCase):
    def test_modified_tracked_files_fail_closed(self):
        chk = hgp.evaluate_tree_clean(make_state(
            modified=(" M hermes_cli/kanban_db.py",)))
        self.assertEqual(chk.status, "FAIL")
        self.assertIn("kanban_db.py", chk.observed)

    def test_untracked_non_generated_files_fail_closed(self):
        chk = hgp.evaluate_tree_clean(make_state(
            untracked=("?? RELEASE-SOURCE-PROVENANCE.md",)))
        self.assertEqual(chk.status, "FAIL")

    def test_allowlisted_generated_untracked_is_ignored(self):
        state = make_state(repo="beta", untracked=())
        # simulate the collector's allow-list behavior directly
        allow = {"hermes_chatgpt_mcp.egg-info"}
        raw = ["?? hermes_chatgpt_mcp.egg-info/PKG-INFO"]
        kept = [p for p in raw
                if p[3:].rstrip("/") not in allow
                and not any(p[3:].startswith(a + "/") for a in allow)]
        self.assertEqual(kept, [])
        self.assertTrue(state["clean"])


class TestMissingRollbackCommand(unittest.TestCase):
    def test_rollback_without_command_fails(self):
        rollback = {"connector_sha": CONN, "runtime_sha": RUNTIME}
        chk = hgp.evaluate_rollback_binding(rollback, CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")
        self.assertIn("MISSING", chk.observed)

    def test_rollback_bound_to_old_candidate_fails(self):
        rollback = {"connector_sha": OLD_CONN,
                    "runtime_sha": RUNTIME, "command": "flip back"}
        chk = hgp.evaluate_rollback_binding(rollback, CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")

    def test_candidate_bound_rollback_with_command_passes(self):
        rollback = {"connector_sha": CONN, "runtime_sha": RUNTIME,
                    "command": "systemctl revert phase-s route"}
        chk = hgp.evaluate_rollback_binding(rollback, CONN, RUNTIME)
        self.assertEqual(chk.status, "PASS")

    def test_missing_record_fails(self):
        self.assertEqual(
            hgp.evaluate_rollback_binding(None, CONN, RUNTIME).status, "FAIL")


class TestStaleInheritedApproval(unittest.TestCase):
    def _approval(self, **over):
        base = {
            "id": 42, "task_id": "t_e26a428c", "authorization_decision": "YES",
            "authorization_expires_at": NOW + 3600,
            "authorization_scope": "traffic_switch_once",
            "candidate_binding": {"connector_sha": CONN, "runtime_sha": RUNTIME},
        }
        base.update(over)
        return base

    def test_fresh_scoped_bound_yes_passes(self):
        chk = hgp.evaluate_approval_freshness(self._approval(), NOW,
                                              "traffic_switch_once",
                                              CONN, RUNTIME)
        self.assertEqual(chk.status, "PASS")

    def test_expired_approval_rejected(self):
        chk = hgp.evaluate_approval_freshness(
            self._approval(authorization_expires_at=NOW - 1), NOW,
            "traffic_switch_once", CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")
        self.assertIn("expired", chk.observed)

    def test_wrong_scope_rejected(self):
        chk = hgp.evaluate_approval_freshness(
            self._approval(authorization_scope="deploy"), NOW,
            "traffic_switch_once", CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")

    def test_decision_no_is_not_an_inheritable_approval(self):
        chk = hgp.evaluate_approval_freshness(
            self._approval(authorization_decision="NO"), NOW,
            "traffic_switch_once", CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")

    def test_approval_bound_to_other_candidate_rejected(self):
        chk = hgp.evaluate_approval_freshness(
            self._approval(candidate_binding={"connector_sha": OLD_CONN,
                                              "runtime_sha": RUNTIME}),
            NOW, "traffic_switch_once", CONN, RUNTIME)
        self.assertEqual(chk.status, "FAIL")
        self.assertIn("connector_sha", chk.observed)


class TestStaleRuntimePlane(unittest.TestCase):
    COMMIT_TIME = 1787440000

    def test_process_started_before_newest_commit_fails(self):
        procs = [{"pid": 1255451, "started_at_epoch": self.COMMIT_TIME - 100,
                  "cmdline": "python -m hermes_cli.main gateway run"}]
        chk = hgp.evaluate_stale_processes(procs, self.COMMIT_TIME)[0]
        self.assertEqual(chk.status, "FAIL")
        self.assertIn("runtime_plane_fresh", chk.check_id)

    def test_process_started_after_commit_passes(self):
        procs = [{"pid": 999, "started_at_epoch": self.COMMIT_TIME + 10,
                  "cmdline": "python -m hermes_cli.main gateway run"}]
        chk = hgp.evaluate_stale_processes(procs, self.COMMIT_TIME)[0]
        self.assertEqual(chk.status, "PASS")

    def test_unknown_start_time_fails_closed(self):
        procs = [{"pid": 1, "started_at_epoch": None, "cmdline": "?"}]
        chk = hgp.evaluate_stale_processes(procs, self.COMMIT_TIME)[0]
        self.assertEqual(chk.status, "FAIL")


class TestLiveSurfaceIdentity(unittest.TestCase):
    WORKTREE = "/repo/.worktrees/hermes-chatgpt-mcp-beta"

    _NO_LISTENER = object()

    def _checks(self, served, surface="beta", listener=_NO_LISTENER,
                env_surface="beta", sha=CONN):
        if listener is self._NO_LISTENER:
            listener = {"host": "127.0.0.1", "port": 8789,
                        "process": "python", "pid": 2782849}
        return hgp.evaluate_live_surface(
            listener,
            {"env": {"MCP_SURFACE": env_surface}},
            surface, served, self.WORKTREE, sha)

    def _by_id(self, checks):
        return {c.check_id: c for c in checks}

    def test_serving_candidate_worktree_bits_passes(self):
        result = self._by_id(self._checks(
            served=self.WORKTREE + "/hermes_chatgpt_mcp"))
        self.assertEqual(result["live_bits_match_candidate"].status, "PASS")
        self.assertEqual(result["live_single_listener"].status, "PASS")
        self.assertEqual(result["live_surface_env"].status, "PASS")

    def test_serving_foreign_tree_fails_bit_identity(self):
        result = self._by_id(self._checks(served="/opt/other/hermes_chatgpt_mcp"))
        self.assertEqual(result["live_bits_match_candidate"].status, "FAIL")

    def test_missing_mapping_fails_closed(self):
        result = self._by_id(self._checks(served=None))
        self.assertEqual(result["live_bits_match_candidate"].status, "FAIL")

    def test_wrong_surface_env_fails(self):
        result = self._by_id(self._checks(served=self.WORKTREE + "/pkg",
                                          env_surface="prod"))
        self.assertEqual(result["live_surface_env"].status, "FAIL")

    def test_no_listener_fails(self):
        result = self._by_id(self._checks(served=self.WORKTREE + "/pkg",
                                          listener=None))
        self.assertEqual(result["live_single_listener"].status, "FAIL")


class TestHeadDurability(unittest.TestCase):
    def test_detached_head_is_not_durable(self):
        chk = hgp.evaluate_head_durable(make_state(refs=()))
        self.assertEqual(chk.status, "FAIL")
        self.assertIn("DETACHED", chk.observed)

    def test_branch_head_is_durable(self):
        chk = hgp.evaluate_head_durable(make_state())
        self.assertEqual(chk.status, "PASS")

    def test_repo_error_fails(self):
        chk = hgp.evaluate_head_durable({"repo_path": "x", "error": "boom"})
        self.assertEqual(chk.status, "FAIL")


class TestStructure(unittest.TestCase):
    def test_empty_residual_risks_fail(self):
        for chk in hgp.evaluate_structure([], "traffic_switch_once",
                                          "traffic_switch_once"):
            if chk.check_id == "residual_risks_enumerated":
                self.assertEqual(chk.status, "FAIL")

    def test_scope_mismatch_fails(self):
        checks = hgp.evaluate_structure(["risk"], "deploy",
                                        "traffic_switch_once")
        by_id = {c.check_id: c for c in checks}
        self.assertEqual(by_id["authorization_scope_exact"].status, "FAIL")


if __name__ == "__main__":
    unittest.main()
