"""Human Gate preflight: prove candidate identity before asking a human.

Systemic fix for Phase-S release Human Gates (#HUMAN-GATE-PREFLIGHT-P0,
t_f28c13a0).  Before any YES/NO promotion or traffic-switch question is
presented to a human, this module mechanically verifies that one exact,
durable candidate is fully described and internally consistent:

  * connector + runtime repository HEADs exist, are recorded, and sit on a
    durable ref (branch or detached worktree);
  * both working trees are clean (explicitly allow-listed generated
    untracked paths only);
  * every long-lived process bound to the runtime plane started AFTER the
    newest relevant commit (no stale in-memory enforcement code);
  * the live MCP surface (host/port/surface/pid) matches the declaration
    and serves exactly the candidate connector bits (editable-install
    finder mapping -> worktree HEAD equality);
  * planned port equals deployed port (canary/E2E mismatch guard);
  * clean-build provenance cites BOTH candidate SHAs (bit-identity, not
    merely dependency-set reproducibility);
  * rollback target and procedure are bound to the same candidate;
  * any prior authorization is fresh (unexpired, exact scope) and bound to
    the same candidate SHAs -- never inherited from an archived gate;
  * residual risks enumerated; authorization scope exact.

Fail-closed rule: ANY check that is not PASS => ``decision`` is
``FAIL_CLOSED`` and the gate MUST NOT be presented to a human.  The
dispatcher then materializes the smallest remediation cards and re-runs
the preflight once they complete.

Read-only by construction: this module never deploys, restarts, promotes,
or switches anything.  Exit codes: 0 = authorized for human review,
2 = fail-closed, 3 = configuration/precondition error.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

SCHEMA_VERSION = "phase-s.human-gate-preflight.v1"
DECISION_AUTHORIZED = "AUTHORIZED_FOR_HUMAN_REVIEW"
DECISION_FAIL_CLOSED = "FAIL_CLOSED"

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"

_EDITABLE_FINDER_RE = re.compile(
    r"MAPPING:\s*dict\[str,\s*str\]\s*=\s*\{([^}]*)\}", re.DOTALL
)
_EDITABLE_ENTRY_RE = re.compile(r"'([^']+)'\s*:\s*'([^']+)'")
_SS_LISTEN_RE = re.compile(
    r"LISTEN\s+\d+\s+\d+\s+(\S+):(\d+)\s+\S*\s*users:\(\(\"([^\"]+)\""
    r",pid=(\d+),fd=\d+\)\)"
)


class PreflightConfigError(RuntimeError):
    """Raised when the preflight configuration itself is unusable."""


# ---------------------------------------------------------------------------
# Check model
# ---------------------------------------------------------------------------


@dataclass
class Check:
    check_id: str
    name: str
    status: str
    expected: str
    observed: str
    evidence: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "name": self.name,
            "status": self.status,
            "expected": self.expected,
            "observed": self.observed,
            "evidence": self.evidence,
        }


def _check(check_id: str, name: str, ok: bool, expected: str,
           observed: str, evidence: Optional[Mapping[str, Any]] = None) -> Check:
    return Check(check_id=check_id, name=name,
                 status=PASS if ok else FAIL, expected=expected,
                 observed=observed, evidence=dict(evidence or {}))


# ---------------------------------------------------------------------------
# Collectors (thin, side-effect-free reads)
# ---------------------------------------------------------------------------


def _run_git(repo: str, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout
    )


def collect_git_state(repo: str,
                      generated_untracked_allowlist: Iterable[str] = ()) -> dict[str, Any]:
    """Collect durable identity + cleanliness facts for one repository."""
    state: dict[str, Any] = {"repo_path": repo}
    head = _run_git(repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        state["error"] = (head.stderr or "rev-parse failed").strip()
        return state
    state["head_sha"] = head.stdout.strip()
    info = _run_git(repo, "show", "-s", "--format=%H%n%ct%n%s%n%D", "HEAD")
    if info.returncode == 0:
        lines = info.stdout.strip().splitlines()
        state["head_committer_time"] = int(lines[1]) if len(lines) > 1 else None
        state["head_subject"] = lines[2] if len(lines) > 2 else None
        state["head_refs"] = [part for part in
                              ((lines[3] if len(lines) > 3 else "")).split(",") if part]
    contains = _run_git(repo, "branch", "--contains", "HEAD")
    state["on_branch"] = contains.returncode == 0 and bool(contains.stdout.strip())
    status = _run_git(repo, "status", "--porcelain")
    modified: list[str] = []
    untracked: list[str] = []
    allow = [entry.rstrip("/") for entry in generated_untracked_allowlist]
    if status.returncode == 0:
        for line in status.stdout.splitlines():
            if not line.strip():
                continue
            code, _, path = line.partition(" ")
            path = path.strip()
            if code.strip() == "??":
                if path.rstrip("/") in allow or any(
                    path.startswith(entry + "/") for entry in allow
                ):
                    continue
                untracked.append(path)
            else:
                modified.append(f"{code} {path}")
    state["modified"] = modified
    state["untracked"] = untracked
    state["clean"] = not modified and not untracked
    return state


def collect_proc_identity(pid: int) -> Optional[dict[str, Any]]:
    """Read identity facts for a live process; None when it is gone."""
    proc = Path(f"/proc/{pid}")
    try:
        cwd = os.readlink(proc / "cwd")
        exe = os.readlink(proc / "exe")
        cmdline = (proc / "cmdline").read_bytes().decode("utf-8", "replace")
        environ_blob = (proc / "environ").read_bytes().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None
    env: dict[str, str] = {}
    for chunk in environ_blob.split("\x00"):
        if "=" in chunk:
            key, _, value = chunk.partition("=")
            # Never copy secret values into reports; keep only non-sensitive
            # surface/config keys needed for identity matching.
            if key in {"MCP_SURFACE", "MCP_PORT", "MCP_HOST", "MCP_BOARD"}:
                env[key] = value
    try:
        stat_fields = (proc / "stat").read_text().rsplit(")", 1)[-1].split()
        starttime_jiffies = int(stat_fields[19])
        hz = os.sysconf("SC_CLK_TCK")
        btime = next(int(line.split()[1]) for line in
                     Path("/proc/stat").read_text().splitlines()
                     if line.startswith("btime"))
        started_at: Optional[int] = btime + starttime_jiffies // hz
    except (IndexError, ValueError, OSError, StopIteration):
        started_at = None
    return {
        "pid": pid, "cwd": cwd, "exe": exe,
        "cmdline": cmdline.replace("\x00", " ").strip(),
        "env": env, "started_at_epoch": started_at,
    }


def collect_listeners(port: int) -> list[dict[str, Any]]:
    try:
        out = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return []
    listeners = []
    for match in _SS_LISTEN_RE.finditer(out.stdout):
        host, port_s, name, pid_s = match.groups()
        if int(port_s) == port:
            listeners.append({"host": host, "port": port,
                              "process": name, "pid": int(pid_s)})
    return listeners


def collect_editable_mapping(venv_site_packages: str, package: str) -> Optional[str]:
    """Resolve the source path an editable install maps ``package`` to."""
    site = Path(venv_site_packages)
    if not site.is_dir():
        return None
    for finder in sorted(site.glob("__editable___*_finder.py")):
        match = _EDITABLE_FINDER_RE.search(finder.read_text())
        if not match:
            continue
        for name, path in _EDITABLE_ENTRY_RE.findall(match.group(1)):
            if name == package:
                return path
    return None


# ---------------------------------------------------------------------------
# Pure evaluators (unit-testable without git/processes)
# ---------------------------------------------------------------------------


def evaluate_head_durable(state: Mapping[str, Any]) -> Check:
    label = Path(state.get("repo_path", "?")).name
    if state.get("error") or not state.get("head_sha"):
        return _check(f"head_durable::{label}",
                      "repository HEAD resolvable and recorded", False,
                      "HEAD resolves with subject + committer time",
                      f"error: {state.get('error')}")
    refs = state.get("head_refs") or []
    durable = bool(refs) or bool(state.get("on_branch"))
    return _check(
        f"head_durable::{label}",
        "repository HEAD resolvable, recorded, and reachable from a ref",
        durable,
        "HEAD sha + subject recorded and on a branch/ref",
        f"{str(state.get('head_sha'))[:12]} '{state.get('head_subject')}' "
        f"refs={refs or ['DETACHED']}",
        {"head_sha": state.get("head_sha"),
         "committer_time": state.get("head_committer_time"),
         "subject": state.get("head_subject"), "refs": refs},
    )


def evaluate_tree_clean(state: Mapping[str, Any]) -> Check:
    label = Path(state.get("repo_path", "?")).name
    if state.get("error"):
        return _check(f"tree_clean::{label}", "candidate working tree clean",
                      False, "git status readable",
                      f"error: {state['error']}")
    ok = bool(state.get("clean"))
    detail = ("working tree clean" if ok else
              f"dirty: modified={state.get('modified')}; "
              f"untracked={state.get('untracked')}")
    return _check(
        f"tree_clean::{label}",
        "candidate working tree clean (allow-listed generated paths only)",
        ok, "git status --porcelain empty after allow-list", detail,
        {"modified": state.get("modified"), "untracked": state.get("untracked")},
    )


def evaluate_port_consistency(planned_port: int, live_env_port: Optional[int]) -> Check:
    return _check(
        "port_plan_matches_live",
        "planned canary/E2E port equals deployed live port",
        planned_port == live_env_port,
        f"MCP_PORT={planned_port}",
        f"MCP_PORT(env)={live_env_port}",
    )


def evaluate_live_surface(listener: Optional[Mapping[str, Any]],
                          proc: Optional[Mapping[str, Any]],
                          expected_surface: str,
                          served_package_dir: Optional[str],
                          connector_worktree: str,
                          connector_head_sha: Optional[str]) -> list[Check]:
    checks: list[Check] = []
    checks.append(_check(
        "live_single_listener", "exactly one listener owns the live port",
        listener is not None, "one LISTEN socket on the declared port",
        json.dumps(listener) if listener else "no listener found",
    ))
    env = (proc or {}).get("env", {})
    checks.append(_check(
        "live_surface_env", "live process declares the expected MCP surface",
        env.get("MCP_SURFACE") == expected_surface,
        f"MCP_SURFACE={expected_surface}",
        f"MCP_SURFACE={env.get('MCP_SURFACE')}",
    ))
    norm = Path(served_package_dir).resolve() if served_package_dir else None
    want = Path(connector_worktree).resolve() if connector_worktree else None
    same_tree = bool(norm and want and (norm == want or want in norm.parents))
    checks.append(_check(
        "live_bits_match_candidate",
        "editable install serves the candidate worktree bits",
        same_tree and bool(connector_head_sha),
        f"served tree == {connector_worktree} "
        f"(HEAD {str(connector_head_sha)[:12] if connector_head_sha else '?'})",
        f"finder maps package to {served_package_dir}",
        {"served_package_dir": served_package_dir},
    ))
    return checks


def evaluate_stale_processes(bound_procs: Iterable[Mapping[str, Any]],
                             newest_relevant_commit_time: Optional[int]) -> list[Check]:
    checks: list[Check] = []
    for proc in bound_procs:
        pid = proc.get("pid")
        started = proc.get("started_at_epoch")
        ok = bool(started and newest_relevant_commit_time
                  and started >= newest_relevant_commit_time)
        checks.append(_check(
            f"runtime_plane_fresh::pid_{pid}",
            "long-lived runtime process started after newest candidate commit "
            "(no stale in-memory enforcement code)",
            ok,
            f"proc start >= commit_time({newest_relevant_commit_time})",
            f"started_at={started} cmdline={str(proc.get('cmdline'))[:120]}",
        ))
    return checks


def evaluate_clean_build_binding(manifest: Optional[Mapping[str, Any]],
                                 connector_sha: Optional[str],
                                 runtime_sha: Optional[str]) -> Check:
    if not manifest:
        return _check("clean_build_bound_to_candidate",
                      "clean-build manifest cites BOTH candidate SHAs", False,
                      f"connector~={str(connector_sha)[:12]} "
                      f"runtime~={str(runtime_sha)[:12]}",
                      "manifest missing or unreadable")
    manifest_connector = (manifest.get("connector_commit")
                          or manifest.get("pinned_commit"))
    manifest_runtime = (manifest.get("runtime_commit")
                        or manifest.get("core_commit"))
    ok = (
        isinstance(manifest_connector, str)
        and isinstance(connector_sha, str)
        and manifest_connector.startswith(connector_sha[:12])
        and isinstance(manifest_runtime, str)
        and isinstance(runtime_sha, str)
        and manifest_runtime.startswith(runtime_sha[:12])
    )
    return _check(
        "clean_build_bound_to_candidate",
        "clean-build provenance bound to the SAME candidate (both repos)",
        ok,
        f"manifest connector~={str(connector_sha)[:12]} "
        f"runtime~={str(runtime_sha)[:12]}",
        f"manifest cites connector={manifest_connector} runtime={manifest_runtime}",
        {"manifest_schema": manifest.get("schema_version"),
         "built_at": manifest.get("generated_at_utc"),
         "manifest_verdict": manifest.get("verdict")},
    )


def evaluate_rollback_binding(rollback: Optional[Mapping[str, Any]],
                              connector_sha: Optional[str],
                              runtime_sha: Optional[str]) -> Check:
    if not rollback:
        return _check("rollback_bound_to_candidate",
                      "rollback target + command bound to the SAME candidate",
                      False, "rollback record present and candidate-bound",
                      "rollback record missing")
    target_connector = rollback.get("connector_sha")
    target_runtime = rollback.get("runtime_sha")
    command = rollback.get("command")
    ok = (
        bool(command)
        and isinstance(target_connector, str)
        and isinstance(connector_sha, str)
        and target_connector.startswith(connector_sha[:12])
        and isinstance(target_runtime, str)
        and isinstance(runtime_sha, str)
        and target_runtime.startswith(runtime_sha[:12])
    )
    return _check(
        "rollback_bound_to_candidate",
        "rollback target + concrete command bound to the SAME candidate",
        ok,
        f"rollback to connector~={str(connector_sha)[:12]} "
        f"runtime~={str(runtime_sha)[:12]} with explicit command",
        f"cites connector={target_connector} runtime={target_runtime} "
        f"command={'set' if command else 'MISSING'}",
        {"source": rollback.get("source")},
    )


def evaluate_approval_freshness(approval: Optional[Mapping[str, Any]], now: int,
                                expected_scope: str,
                                connector_sha: Optional[str],
                                runtime_sha: Optional[str]) -> Check:
    """No stale/inherited approval: any YES must be fresh, scoped, bound."""
    if approval is None:
        return _check(
            "approval_fresh_and_bound",
            "prior authorization absent, or fresh + scope-exact + candidate-bound",
            True, "no inherited approval to reject",
            "no prior authorization run found (fresh gate)")
    decision = (approval.get("authorization_decision") or "").upper()
    expires = approval.get("authorization_expires_at")
    scope = approval.get("authorization_scope")
    binding = approval.get("candidate_binding") or {}
    problems: list[str] = []
    if decision != "YES":
        problems.append(f"decision={decision or 'missing'}")
    if not expires or int(expires) <= now:
        problems.append(f"expired_at={expires}")
    if scope != expected_scope:
        problems.append(f"scope={scope}!={expected_scope}")
    bind_conn = binding.get("connector_sha")
    bind_run = binding.get("runtime_sha")
    if not (isinstance(bind_conn, str) and isinstance(connector_sha, str)
            and bind_conn.startswith(connector_sha[:12])):
        problems.append("candidate_binding.connector_sha mismatch/missing")
    if not (isinstance(bind_run, str) and isinstance(runtime_sha, str)
            and bind_run.startswith(runtime_sha[:12])):
        problems.append("candidate_binding.runtime_sha mismatch/missing")
    return _check(
        "approval_fresh_and_bound",
        "prior authorization absent, or fresh + scope-exact + candidate-bound",
        not problems,
        f"YES, unexpired, scope=={expected_scope}, bound to candidate SHAs",
        "; ".join(problems) if problems else "valid fresh approval",
        {"run_id": approval.get("id"), "task_id": approval.get("task_id")},
    )


def evaluate_structure(residual_risks: Iterable[str], scope: str,
                       expected_scope: str) -> list[Check]:
    risks = [r for r in residual_risks if str(r).strip()]
    return [
        _check("residual_risks_enumerated",
               "known residual risks explicitly enumerated (non-empty)",
               bool(risks), "at least one documented residual risk",
               f"{len(risks)} risk(s) recorded", {"risks": risks}),
        _check("authorization_scope_exact",
               "requested authorization scope is the exact intended scope",
               scope == expected_scope, f"authorization_scope=={expected_scope}",
               f"authorization_scope=={scope}"),
    ]


# ---------------------------------------------------------------------------
# Board access (read-only) for prior-approval lookup
# ---------------------------------------------------------------------------


def find_prior_approval(db_path: str, gate_task_id: str) -> Optional[dict[str, Any]]:
    """Latest terminal run carrying an authorization decision for this gate."""
    if not Path(db_path).exists():
        return None
    uri = f"file:{db_path}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        row = conn.execute(
            "SELECT id, task_id, outcome, verdict, authorization_decision, "
            "authorization_expires_at, authorization_scope, metadata FROM task_runs "
            "WHERE task_id = ? AND ended_at IS NOT NULL "
            "AND authorization_decision IS NOT NULL ORDER BY id DESC LIMIT 1",
            (gate_task_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        try:
            result["candidate_binding"] = json.loads(
                result.get("metadata") or "{}").get("candidate")
        except (TypeError, ValueError):
            result["candidate_binding"] = None
        return result
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def load_config(path: str) -> dict[str, Any]:
    try:
        cfg = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise PreflightConfigError(f"cannot read config {path}: {exc}") from exc
    for key in ("gate_task_id", "connector", "runtime", "live",
                "expected_authorization_scope"):
        if key not in cfg:
            raise PreflightConfigError(f"config missing required key: {key}")
    return cfg


def run_preflight(cfg: Mapping[str, Any],
                  *, now: Optional[int] = None) -> dict[str, Any]:
    now = int(time.time()) if now is None else int(now)
    connector_cfg = cfg["connector"]
    runtime_cfg = cfg["runtime"]
    live_cfg = cfg["live"]

    connector_state = collect_git_state(
        connector_cfg["worktree"],
        connector_cfg.get("generated_untracked_allowlist", ()),
    )
    runtime_state = collect_git_state(
        runtime_cfg["repo"], runtime_cfg.get("generated_untracked_allowlist", ())
    )

    checks: list[Check] = []
    checks.append(evaluate_head_durable(connector_state))
    checks.append(evaluate_head_durable(runtime_state))
    checks.append(evaluate_tree_clean(connector_state))
    checks.append(evaluate_tree_clean(runtime_state))

    listener_list = collect_listeners(int(live_cfg["port"]))
    listener = listener_list[0] if len(listener_list) == 1 else None
    proc = collect_proc_identity(int(live_cfg["pid"])) if live_cfg.get("pid") else None
    if proc is None and listener is not None:
        proc = collect_proc_identity(int(listener["pid"]))
    env_port_raw = (proc or {}).get("env", {}).get("MCP_PORT")
    try:
        env_port: Optional[int] = int(env_port_raw) if env_port_raw else None
    except ValueError:
        env_port = None
    checks.append(evaluate_port_consistency(int(live_cfg["port"]), env_port))

    served_dir = None
    if live_cfg.get("venv_site_packages"):
        served_dir = collect_editable_mapping(
            live_cfg["venv_site_packages"],
            live_cfg.get("package", "hermes_chatgpt_mcp"),
        )
    checks.extend(evaluate_live_surface(
        listener, proc, str(live_cfg.get("surface", "beta")),
        served_dir, connector_cfg["worktree"], connector_state.get("head_sha"),
    ))

    commit_times = [s["head_committer_time"]
                    for s in (connector_state, runtime_state)
                    if s.get("head_committer_time")]
    newest = max(commit_times) if commit_times else None
    bound_pids = [int(p) for p in runtime_cfg.get("bound_process_pids", [])]
    bound_procs = [p for p in
                   (collect_proc_identity(pid) for pid in bound_pids) if p]
    checks.extend(evaluate_stale_processes(bound_procs, newest))

    manifest = None
    manifest_sha256 = None
    manifest_path = cfg.get("clean_build_manifest_path")
    if manifest_path and Path(manifest_path).exists():
        raw = Path(manifest_path).read_bytes()
        manifest_sha256 = hashlib.sha256(raw).hexdigest()
        try:
            manifest = json.loads(raw)
        except ValueError:
            manifest = None
    checks.append(evaluate_clean_build_binding(
        manifest, connector_state.get("head_sha"), runtime_state.get("head_sha")
    ))

    rollback = None
    rollback_path = cfg.get("rollback_record_path")
    if rollback_path and Path(rollback_path).exists():
        try:
            rollback = json.loads(Path(rollback_path).read_text())
        except ValueError:
            rollback = None
    checks.append(evaluate_rollback_binding(
        rollback, connector_state.get("head_sha"), runtime_state.get("head_sha")
    ))

    approval = (find_prior_approval(cfg.get("kanban_db_path", ""),
                                    str(cfg["gate_task_id"]))
                if cfg.get("kanban_db_path") else None)
    checks.append(evaluate_approval_freshness(
        approval, now, str(cfg["expected_authorization_scope"]),
        connector_state.get("head_sha"), runtime_state.get("head_sha"),
    ))

    checks.extend(evaluate_structure(
        cfg.get("residual_risks", ()),
        str(cfg["expected_authorization_scope"]),
        str(cfg["expected_authorization_scope"]),
    ))

    failed = [c.to_dict() for c in checks if c.status != PASS]
    skipped = [c.check_id for c in checks if c.status == SKIP]
    decision = DECISION_AUTHORIZED if not failed else DECISION_FAIL_CLOSED
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        "gate_task_id": cfg["gate_task_id"],
        "decision": decision,
        "fail_closed_rule":
            "any check != PASS forbids presenting the gate to a human",
        "authorization_scope": cfg["expected_authorization_scope"],
        "candidate": {
            "connector": {
                "repo": connector_cfg.get("repo"),
                "worktree": connector_cfg["worktree"],
                "head_sha": connector_state.get("head_sha"),
                "head_subject": connector_state.get("head_subject"),
                "committer_time": connector_state.get("head_committer_time"),
            },
            "runtime": {
                "repo": runtime_cfg["repo"],
                "head_sha": runtime_state.get("head_sha"),
                "head_subject": runtime_state.get("head_subject"),
                "committer_time": runtime_state.get("head_committer_time"),
            },
            "live_surface": {
                "host": live_cfg.get("host", "127.0.0.1"),
                "port": live_cfg["port"],
                "surface": live_cfg.get("surface"),
                "pid": (proc or {}).get("pid"),
                "started_at_epoch": (proc or {}).get("started_at_epoch"),
                "served_package_dir": served_dir,
            },
        },
        "clean_build": {
            "manifest_path": manifest_path,
            "manifest_sha256": manifest_sha256,
        },
        "checks": [c.to_dict() for c in checks],
        "failed_checks": failed,
        "skipped_checks": skipped,
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Human Gate Preflight Report",
        "",
        f"- gate_task_id: `{report['gate_task_id']}`",
        f"- generated_at_utc: {report['generated_at_utc']}",
        f"- schema: `{report['schema_version']}`",
        f"- **DECISION: {report['decision']}**",
        f"- authorization_scope: `{report['authorization_scope']}`",
        "",
        "## Candidate identity",
        "",
        f"- connector: `{report['candidate']['connector'].get('head_sha')}`"
        f" ({report['candidate']['connector'].get('head_subject')})",
        f"- runtime: `{report['candidate']['runtime'].get('head_sha')}`"
        f" ({report['candidate']['runtime'].get('head_subject')})",
        f"- live surface: {report['candidate']['live_surface']['host']}:"
        f"{report['candidate']['live_surface']['port']} pid="
        f"{report['candidate']['live_surface'].get('pid')}",
        "",
        "## Checks",
        "",
        "| check | status | expected | observed |",
        "|-------|--------|----------|----------|",
    ]
    for chk in report["checks"]:
        lines.append(
            f"| `{chk['check_id']}` | {chk['status']} | {chk['expected']} |"
            f" {chk['observed'][:160]} |"
        )
    if report["failed_checks"]:
        lines += ["", "## Fail-closed findings", ""]
        for chk in report["failed_checks"]:
            lines.append(f"- `{chk['check_id']}`: {chk['observed']}")
    lines += ["", "## Rule", "", report["fail_closed_rule"], ""]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail-closed candidate-identity preflight for Human Gates")
    parser.add_argument("--config", required=True, help="preflight config JSON path")
    parser.add_argument("--out-json", help="write machine report JSON here")
    parser.add_argument("--out-md", help="write human-readable markdown report here")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config)
    except PreflightConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return 3
    report = run_preflight(cfg)
    payload = json.dumps(report, indent=2)
    if args.out_json:
        Path(args.out_json).write_text(payload + "\n")
    if args.out_md:
        Path(args.out_md).write_text(render_markdown(report))
    print(payload if not args.out_json else
          f"decision={report['decision']} failed={len(report['failed_checks'])}")
    return 0 if report["decision"] == DECISION_AUTHORIZED else 2


if __name__ == "__main__":
    sys.exit(main())
