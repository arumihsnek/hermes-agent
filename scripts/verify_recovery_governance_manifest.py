#!/usr/bin/env python3
"""Verify an external, final-HEAD-bound recovery candidate manifest."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any


def _git(repo: Path, *args: str, binary: bool = False) -> str | bytes:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=not binary,
    )
    return result.stdout


def verify_manifest(
    manifest: dict[str, Any], repo: str | Path, *, expected_head: str | None = None
) -> dict[str, Any]:
    root = Path(repo).resolve()
    head = str(_git(root, "rev-parse", "HEAD")).strip()
    if expected_head is not None and head != expected_head:
        raise ValueError(f"repository HEAD mismatch: {head} != {expected_head}")
    if manifest.get("candidate_head") != head:
        raise ValueError("manifest candidate_head does not equal repository HEAD")

    baseline = str(manifest.get("baseline") or manifest.get("merge_base") or "")
    if not baseline:
        raise ValueError("manifest baseline is required")
    merge_base = str(_git(root, "merge-base", baseline, head)).strip()
    if manifest.get("merge_base") != merge_base or merge_base != baseline:
        raise ValueError("manifest merge-base is not the declared baseline")

    commits = str(_git(root, "rev-list", "--reverse", f"{baseline}..{head}")).splitlines()
    if manifest.get("ordered_commit_list") != commits:
        raise ValueError("manifest ordered commit list differs from rev-list")

    patch = bytes(_git(root, "diff", "--binary", f"{baseline}..{head}", binary=True))
    patch_sha = hashlib.sha256(patch).hexdigest()
    if manifest.get("patch_sha256") != patch_sha:
        raise ValueError("manifest patch SHA256 differs from reproducible diff")

    files = str(_git(root, "diff", "--name-only", f"{baseline}..{head}")).splitlines()
    if manifest.get("changed_files") != files:
        raise ValueError("manifest changed_files differs from reproducible diff")

    diffstat = str(_git(root, "diff", "--stat", f"{baseline}..{head}"))
    if manifest.get("diffstat") != diffstat:
        raise ValueError("manifest diffstat differs from reproducible diff")

    return {
        "ok": True,
        "candidate_head": head,
        "baseline": baseline,
        "commit_count": len(commits),
        "patch_sha256": patch_sha,
        "changed_file_count": len(files),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--expected-head")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    print(json.dumps(verify_manifest(manifest, args.repo, expected_head=args.expected_head), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
