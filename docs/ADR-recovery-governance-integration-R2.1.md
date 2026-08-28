# ADR-recovery-governance-integration-R2.1 — Pin the integration candidate deterministically

Date: 2026-08-28
Status: Accepted (R2.1 amendment to docs/recovery-governance-primitives-candidate-20260824.json)
Kanban: t_30ce0520 (RECOVERY-GOVERNANCE-INTEGRATION-R2.1)
Parent review: t_e1994ef1 (REVIEW R2 NEEDS_CHANGES)
Parent candidate: 5101783abf (recovery/governance-primitives-remediation-3-t5eb2daf2)
Integration head (pre-amendment): 983c4af8149a62266f6c4fd2b49f6092fbb2591b
Amendement commit: f62c037650480080174637464fc703a3f7ab7aa0
Integration head (post-amendment): f62c037650480080174637464fc703a3f7ab7aa0 (advances by one docs-only commit)

## Context

The original review (REVIEW R2, t_e1994ef1) closed the standalone PoC
candidate as NEEDS_CHANGES for six blockers, B1–B6. B5 was the
manifest-identity mismatch: the prior candidate-manifest's
`candidate_commit` field pointed at an obsolete sub-commit (427715d)
while the actual PoC head was b379966; the manifest therefore could
not be self-verified by a reader.

The B1–B6 fix landed across the isolated
`recovery/governance-primitives-remediation-3-t5eb2daf2` branch
(tipping at `5101783abf`, tag `recovery-governance-remediation-final-20260825`),
and the remediation-3 branch was merged into the integration branch
`integration/recovery-governance-r2` at the merge commit
`983c4af8149a62266f6c4fd2b49f6092fbb2591b` (the "dogfood floor-guard-G11"
line). At that point the manifest at
`docs/recovery-governance-primitives-candidate-20260824.json` still
described the pre-merge remediation-3 candidate:

  - `branch: recovery/governance-primitives-remediation-3-t5eb2daf2`
  - `candidate_head: bound by annotated tag; resolve with: git rev-parse recovery-governance-remediation-final-20260825^{commit}`
  - `worktree: /home/ubuntu/.hermes/kanban/boards/hermes-chatgpt-mcp/workspaces/t_5eb2daf2/wt`

None of those resolve to a real, remotable integration candidate. The
remediation-3 branch was a short-lived isolated line; it will not
survive the dispatcher reclaim cycle. A reader who pulled the
integration branch and ran the documented
`identity.verification_commands` would have been pointed at a ref
that does not exist in the integration lineage, breaking the
manifest's "self-verification" promise (the entire B7 closure
mechanism).

## Decision

Treat the integration merge `983c4af814` as the canonical candidate
head and regenerate the manifest to describe that head. The
amendment is local-only:

1. **`identity.candidate_head`** is now `983c4af8149a62266f6c4fd2b49f6092fbb2591b`
   resolved via `git rev-parse integration/recovery-governance-r2`. The
   tag-binding mechanism is preserved as `merge_commits.remediation_tip_tag`
   for traceability of where the B1–B6 code originated, but it is no
   longer the candidate head.

2. **`branch`** is now `integration/recovery-governance-r2` and
   **`worktree`** is `/home/ubuntu/hermes-agent/.worktrees/t_78efbd04`.
   These are the actual remotable surface.

3. **`patch_diff_sha256`** is recomputed for two sub-ranges so a
   reader can verify the B1–B6 contribution independently of the
   floor-guard G7–G10 contribution:
     - `165d1849..5101783abf` (remediation-only, B1–B6 + manifest):
       `962dda7d47a190857096f979a93da0eaaba2d2d7c7f222fe16e26878c5707cba`
     - `165d1849..983c4af814` (full integration, + floor-guard G7–G10):
       `cad2560e11f464f9cc1bff04efed3707badee8d2238d44a76fe76fafc1a0fdde`
   The historical `code_freeze_diff_sha256` (at `76570b62d7`) is
   preserved for forensic cross-check.

4. **`identity.verification_commands`** is updated to use the
   integration branch ref directly. `git diff --check` over the
   integration range returns 0 lines (whitespace-clean), so
   `porcelain_clean_required: true` is a stable invariant.

5. **`b6_non_retroauthorization_evidence`** documents the B6 closure
   by direct readback of the production
   `hermes_cli/recovery_governance.py` module functions, not by
   inventing a literal deny-list. The structural invariant — that
   `t_64d182d4` is not in the canonical `tasks` table, so
   `materialize_human_gate` raises "target task does not exist" and
   `authority_status` returns `task_missing` (not `authority_missing`)
   — is the entire defense.

6. **`implementation_commits_ordered`** is extended from the prior
   11-commit remediation series to the 23-commit integration series,
   marking first-parent (R2 base) and second-parent (remediation-3)
   attribution explicitly so a reader can tell which commits are
   B1–B6 and which are floor-guard G7–G10.

7. **`r2_1_amendment_evidence`** is a new top-level field that
   captures the R2.1 task, parent review, intent, scope, and
   out-of-scope attestations. The amendment is bounded: it does not
   touch the B1–B6 mechanism, the canonical board, the dispatcher,
   or live main.

## What this ADR does NOT do

- It does NOT introduce a new B-blocker. B1–B6 are unchanged in
  mechanism, tests, and behavior. B7's "manifest regenerated from
  final commit graph" closure is updated to also cover the
  integration (R2.1) amendment.
- It does NOT alter the floor-guard G7–G10 commit series or the
  integration merge itself.
- It does NOT push, open, or merge any PR. Pushing the integration
  branch is part of the R2.1 task scope, but PR creation/merge is
  the next card (independent acceptance).
- It does NOT mutate the canonical board, the live main branch, the
  canonical DB fixture, or any kanban dashboard state.
- It does NOT perform any deploy/restart/OAuth/DCR/traffic change or
  Human Gate decision.

## Why this is enough for B5 closure (manifest identity deterministic)

REVIEW R2 finding B5 was that the prior manifest's `candidate_commit`
did not match the head, making the manifest unverifiable. The fix
satisfies each leg of the test:

- A reader cloning `integration/recovery-governance-r2` and running
  the documented `identity.verification_commands` against the
  worktree at `/home/ubuntu/hermes-agent/.worktrees/t_78efbd04` will
  see `merge_base` == `165d1849e25c7653a4c1879ca8410475eb8a7d52`,
  `candidate_head` == `983c4af8149a62266f6c4fd2b49f6092fbb2591b`,
  and the two `patch_diff_sha256` values matching the recomputed
  values above.
- A reader verifying B1–B6 in isolation can use the
  remediation-only sub-range and tag (`5101783abf` /
  `recovery-governance-remediation-final-20260825`) without checking
  out the integration branch.
- A reader verifying the floor-guard G7–G10 contribution can use the
  first-parent sub-range (`165d1849..c1e7f664d2`) which is
  preserved across the integration merge.
- The manifest is no longer the only place this identity is pinned:
  the integration merge commit message itself enumerates the B1–B6
  closures, the first/second parents, the merge-base, the
  verification commands, and the tag binding. The merge commit
  serves as a redundant, git-native identity record that survives
  manifest mutations.

## Consequences

- Independent acceptance generation (the next card after R2.1) can
  use the integration branch ref and the documented verification
  commands without re-deriving the candidate identity.
- Any future amendment to the integration branch (B7 follow-ups,
  remediation rounds beyond B1–B6) must update this manifest in
  the same way, or the deterministic identity will drift.
- The tag `recovery-governance-remediation-final-20260825` stays on
  `5101783abf` as a permanent forensic anchor for the B1–B6
  remediation series, even after the remediation-3 branch is
  garbage-collected.
- This ADR is not a substitute for a separate post-acceptance
  governance ADR (the B-blockers, scope of governance primitives,
  and a threat model) — that work belongs to a future
  GOVERNANCE-CHARTER card, not to R2.1.
