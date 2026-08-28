# ADR-recovery-governance-integration-R2.1 — Pin the integration candidate deterministically

Date: 2026-08-28
Status: Accepted (R2.1 amendment at 43b007a; R2.2 follow-up at the next tag-resolved tip)
Kanban: t_30ce0520 (R2.1), t_39ed6c63 (R2.2)
Parent review: t_e1994ef1 (REVIEW R2 NEEDS_CHANGES)
Parent candidate: 5101783abf (recovery/governance-primitives-remediation-3-t5eb2daf2)
Integration merge: 983c4af8149a62266f6c4fd2b49f6092fbb2591b
R2.1 amendement commit: 43b007aa30f1e4da850ad6f75477d16cc3b83e82
Stable external anchor: annotated tag integration-recovery-governance-r2-candidate-20260828 (moved to the amend-tip after each manifest regeneration)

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

1. **`identity.candidate_head`** is now resolved via a stable
   external anchor: the annotated tag
   `integration-recovery-governance-r2-candidate-20260828`. The tag
   is the canonical resolution path (moved to the amend-tip via
   `git tag -f ...` after each R2.1 manifest regeneration). A
   literal SHA is also recorded
   (`identity.candidate_head_at_last_amend`) for forensic
   reference, but the verification commands always re-resolve via
   the tag. The tag-binding mechanism for the pre-merge
   remediation-3 candidate is preserved as
   `merge_commits.remediation_tip_tag` for traceability of where
   the B1–B6 code originated, but it is no longer the integration
   head.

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
  `candidate_head` resolves via the
  `integration-recovery-governance-r2-candidate-20260828` tag, and
  the two `patch_diff_sha256` values match the recomputed values
  above.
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

## R2.3 follow-up (t_4b6b28b4) — reject archived historical tasks from retroauthorization

Kanban: t_4b6b28b4 (RECOVERY-GOVERNANCE-B6-R3)
Reviewer: t_df66ba6d (REVIEW R2.2 NEEDS_CHANGES)
Date: 2026-08-28
Candidate under review: 8efe12c24d

R2.2's manifest claimed "t_64d182d4 is not present in the canonical board"
as the B6 non-retroauthorization invariant. That claim was false —
t_64d182d4 exists in the canonical hermes-chatgpt-mcp board with
status=archived — and `materialize_human_gate` lacked a status filter
(`SELECT 1 FROM tasks WHERE id=?` with no predicate), so an archived
historical task could still bind a new gate (reviewer repro attached to
the human session: `ensure_governance_schema` on the canonical DB, then
`materialize_human_gate(task_id='t_64d182d4')` returned successfully
instead of raising).

R2.3 keeps B1–B5 unchanged and adds a narrow, deterministic denial in
`hermes_cli/recovery_governance.py:materialize_human_gate`:

  row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
  if row is None: raise ValueError("target task does not exist: ...")
  if row["status"] in ("done", "archived"):
      raise ValueError("target task status is terminal and cannot be retroauthorized: <id> [<status>]")

Coverage: `tests/hermes_cli/test_b6_r3_archived_status_filter.py` (5 cases)
— t_64d182d4 archived denied (the canonical shape), arbitrary done denied,
active governed task still materializes, nonexistent still fails distinctly,
and a failed archived attempt does not block later active materializations.
The filter is inside the same `write_txn` as the INSERT+task binding, so
no partial auth row can survive and racing an archive is not a bypass.

The manifest's `b6_non_retroauthorization_evidence` section is reconciled
to canonical DB truth (row exists with status=archived; the prior task-missing
claim was an error) and now documents the status-filtered invariant and
readback. R2.3 is bounded to `materialize_human_gate`, the new test file,
the manifest, and this ADR appendix — no redesign of B1–B5, no live-main
touch, no deploy/restart/promotion/protected merge, and no branch protection
changes. Independent acceptance for R2.2 is the next card (t_f2f93df9) and
follows R2.3.

## R2.2 follow-up (t_39ed6c63) — break the SHA-amend loop

Kanban: t_39ed6c63 (RECOVERY-GOVERNANCE-INTEGRATION-R2.2)
Date: 2026-08-28

The R2.1 amendment (43b007a) shipped with literal SHA fields that did
not match any commit on the integration branch:

  - `identity.candidate_head: f62c037650...` — never committed to
    `integration/recovery-governance-r2`
  - `implementation_commits_ordered[23].sha: f62c037650...` — same

The R2.1 fields read as if the manifest were self-referential
("this commit references itself"), but the SHA referenced is not on
the branch, so a verifier running the documented
`identity.verification_commands` against the live branch would see
a mismatch and could not self-verify the manifest.

The R2.1 design could not be fixed by amending 43b007a with a new
literal SHA, because that creates the same self-reference problem
at the next generation: a manifest whose `candidate_head` is a
literal SHA can only ever point at a *prior* commit (its parent),
not at itself, so each generation must lie about its own tip or
risk being unverifiable. The body's instruction was to "document
the invariant using tag-resolved identity instead of looping
amend/tag cycles."

R2.2 therefore breaks the loop by:

1. Making `identity.candidate_head` a *symbolic* reference:
   `RESOLVED_AT_READ_TIME_VIA_TAG`. The verification commands
   re-resolve via `git rev-parse
   integration-recovery-governance-r2-candidate-20260828^{commit}`,
   so the manifest never claims a literal SHA for the live tip.
2. Replacing the two broken literal SHAs with the SHA of the
   *prior* amendement commit (43b007a itself), which is a real,
   reachable commit on the branch. This is honest: at the time
   R2.2 is committed, 43b007a is the previous tip, and the
   annotated tag is about to be moved from 43b007a to the new tip.
3. Adding `r2_1_amendement_note` and `candidate_head_at_last_amend_note`
   that explicitly document the rule: re-resolve via the tag, the
   literal SHA is forensic only.
4. Recording the R2.1 commit's *subject* in the manifest so a
   reader can locate the prior amendement even if the literal SHA
   later drifts (subjects are immutable in git).

Out of scope for R2.2 (unchanged from R2.1): live main, deploy,
restart, OAuth/DCR, traffic, Human Gate, gate normalization,
accept/reparent of t_c7bc15c6, canonical board fixture mutation.

After R2.2 lands, the deterministic identity contract is:

  - **Live tip:** resolve `integration-recovery-governance-r2-candidate-20260828^{commit}`
  - **Prior amendement (forensic):** 43b007a (R2.1), and now
    this R2.2 commit will be the prior amendement for any R2.3
  - **Merge base:** 165d1849 (unchanged)
  - **Reachable from integration branch:** every literal SHA in
    the manifest is reachable via `git merge-base --is-ancestor`
