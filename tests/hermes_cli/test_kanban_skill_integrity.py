"""Regressions for #kanban-skill-integrity-20260822 (KANBAN-SKILL-VALIDATION-P0).

Phase-S dogfood liveness failure: cards were created with
``assignee="operator", skills=["operator"]``. ``operator`` is the worker
PROFILE (execution lane), not a registered skill bundle, so every spawned
worker crashed at bootstrap with ``Error: Unknown skill(s): operator``
(runs 948-952), burning retry budget on a deterministic misconfiguration
before any task logic ran.

Two fail-closed boundaries are covered here:

1. ``create_task`` rejects role-as-skill attachments at the canonical
   write boundary (assignee echoed back as a skill entry).
2. The dispatcher quarantines unresolvable ``skills[]`` BEFORE claiming /
   spawning, with a typed ``skill_quarantined`` event, WITHOUT consuming
   retry budget — so legacy/imported cards carrying bogus attachments can
   never crash-loop a worker again.

Valid registered skills must keep flowing, and ``skills=None`` must stay
the default "no forced preload" contract.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb


VALID_SKILL = "real-skill"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Fresh HERMES_HOME with a clean kanban DB and a seeded skill registry.

    The registry is populated with one real skill so the dispatcher's
    empty-registry fail-open stays inert and the pre-spawn gate actually
    arms (mirrors production, where the bundled registry is never empty).
    """
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()

    skill_dir = home / "skills" / VALID_SKILL
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        f"name: {VALID_SKILL}\n"
        "description: test fixture skill\n"
        "---\n"
        "fixture body\n",
        encoding="utf-8",
    )
    # Production registries always ship the dispatcher's mandatory review
    # preload; mirror that so the review-lane gate can arm realistically.
    review_dir = home / "skills" / "sdlc-review"
    review_dir.mkdir(parents=True)
    (review_dir / "SKILL.md").write_text(
        "---\n"
        "name: sdlc-review\n"
        "description: test fixture review skill\n"
        "---\n"
        "fixture body\n",
        encoding="utf-8",
    )
    # Pin the registry root the gate inspects (module attr may have been
    # computed from a different HERMES_HOME earlier in the pytest process).
    from tools import skills_tool
    monkeypatch.setattr(skills_tool, "SKILLS_DIR", home / "skills")
    return home


@pytest.fixture
def conn(kanban_home):
    with kb.connect() as c:
        yield c


@pytest.fixture
def spy_spawn(monkeypatch):
    """Record spawned task ids; stand in for the real worker spawner."""
    calls: list[str] = []

    def _spawn(task, workspace_path, board=None):
        calls.append(task.id)
        return 424242

    monkeypatch.setattr(kb, "_memory_pressure_level", lambda: "unknown")
    monkeypatch.setattr(kb, "resolve_workspace",
                        lambda claimed, board=None: "/tmp/kanban-skill-test-ws")
    # Fresh tmp HERMES_HOME has no real profiles; the dispatcher's
    # spawnability probe must pass so the skills gate / spawn is reached.
    monkeypatch.setattr("hermes_cli.profiles.profile_exists",
                        lambda name: True)
    return _spawn, calls


# ---------------------------------------------------------------------------
# Boundary 1: create_task rejects role-as-skill at the write boundary
# ---------------------------------------------------------------------------

def test_create_assignee_without_skills_is_accepted(conn):
    """(a) assignee=operator + skills=null is the normal routing shape."""
    tid = kb.create_task(
        conn, title="plain operator card", assignee="operator", skills=None,
    )
    row = conn.execute(
        "SELECT assignee, skills FROM tasks WHERE id = ?", (tid,)
    ).fetchone()
    assert row["assignee"] == "operator"
    assert row["skills"] in (None, ""), "empty/null skills must persist as-is"


def test_create_rejects_role_echoed_as_skill(conn):
    """(b) assignee=operator + skills=["operator"] must be rejected at
    creation with a self-explanatory error — never persisted."""
    with pytest.raises(ValueError, match="assignee"):
        kb.create_task(
            conn, title="phase-s canary", assignee="operator",
            skills=["operator"],
        )
    # Nothing leaked into the board: no task row carries the bogus pair.
    rows = conn.execute(
        "SELECT id, skills FROM tasks WHERE skills LIKE '%operator%'"
    ).fetchall()
    assert rows == [], "role-as-skill attachment must not be persisted"


def test_create_role_guard_is_case_insensitive(conn):
    """The Phase-S failure class is echo-matching, so 'Operator' must be
    caught with the same typed rejection as 'operator'."""
    with pytest.raises(ValueError, match="assignee"):
        kb.create_task(
            conn, title="case variant", assignee="Operator",
            skills=["Operator"],
        )


def test_create_still_accepts_registered_skills_alongside_assignee(conn):
    """A task may pin real capabilities even when the name differs from
    the assignee — the guard targets role echoes only."""
    tid = kb.create_task(
        conn, title="legit pinning", assignee="operator",
        skills=[VALID_SKILL],
    )
    row = conn.execute(
        "SELECT skills FROM tasks WHERE id = ?", (tid,)
    ).fetchone()
    assert json.loads(row["skills"]) == [VALID_SKILL]


# ---------------------------------------------------------------------------
# Boundary 2: dispatcher quarantines unresolvable skills before spawn
# ---------------------------------------------------------------------------

def _seed_legacy_card(conn, *, skills: list[str], assignee: str = "operator") -> str:
    """Insert a READY card whose skills[] bypasses create_task validation.

    Simulates the legacy/imported population (cards created before the
    boundary existed, or written by external importers straight to the
    DB) — the exact state t_73366fae / t_0cfa9a0e were found in.
    """
    tid = kb.create_task(conn, title="legacy card", assignee=assignee)
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status = 'ready', skills = ? WHERE id = ?",
            (json.dumps(skills), tid),
        )
    return tid


def _task_row(conn, tid: str):
    return conn.execute(
        "SELECT status, block_kind, consecutive_failures FROM tasks "
        "WHERE id = ?",
        (tid,),
    ).fetchone()


def _quarantine_events(conn, tid: str) -> list[dict]:
    rows = conn.execute(
        "SELECT payload FROM task_events "
        "WHERE task_id = ? AND kind = 'skill_quarantined'",
        (tid,),
    ).fetchall()
    return [json.loads(r["payload"]) for r in rows]


def test_dispatch_quarantines_legacy_unknown_skill_before_spawn(
    conn, spy_spawn,
):
    """(d) A legacy card with skills=["operator"] must be parked BEFORE
    claim/spawn with a typed event, and must NOT consume retry budget."""
    _spawn, calls = spy_spawn
    tid = _seed_legacy_card(conn, skills=["operator"])

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == [(tid, "unknown_skill")]
    assert calls == [], "worker must never spawn for unresolvable skills"

    row = _task_row(conn, tid)
    assert row["status"] == "blocked"
    assert row["block_kind"] == "capability"
    assert row["consecutive_failures"] == 0, (
        "static misconfiguration must not burn retry budget"
    )

    events = _quarantine_events(conn, tid)
    assert len(events) == 1
    assert events[0]["reason"] == "unknown_skill"
    assert events[0]["retry_budget_consumed"] is False


def test_quarantine_is_stable_across_ticks(conn, spy_spawn):
    """A quarantined card leaves the ready queue (status=blocked), so the
    next tick neither re-quarantines nor spawns it — no crash loop."""
    _spawn, calls = spy_spawn
    tid = _seed_legacy_card(conn, skills=["operator"])

    kb.dispatch_once(conn, spawn_fn=_spawn)
    second = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert calls == []
    assert second.skill_quarantined == []
    assert _task_row(conn, tid)["status"] == "blocked"
    assert len(_quarantine_events(conn, tid)) == 1


def test_dispatch_quarantines_any_unknown_skill_not_just_roles(conn, spy_spawn):
    """The gate is general: any name absent from the registry quarantines,
    whether or not it happens to equal the assignee."""
    _spawn, calls = spy_spawn
    tid = _seed_legacy_card(conn, skills=["definitely-not-a-skill"],
                            assignee="operator")

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == [(tid, "unknown_skill")]
    assert calls == []
    assert _task_row(conn, tid)["block_kind"] == "capability"


def test_dispatch_spawns_card_with_valid_registered_skill(conn, spy_spawn):
    """(c) Registered skills keep working end-to-end: the card is claimed,
    spawned exactly once, and the retry counter stays untouched."""
    _spawn, calls = spy_spawn
    tid = kb.create_task(
        conn, title="valid skill flows", assignee="operator",
        skills=[VALID_SKILL],
    )

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == []
    assert calls == [tid]
    assert _task_row(conn, tid)["consecutive_failures"] == 0


def test_dispatch_mixed_valid_and_unknown_is_fail_closed(conn, spy_spawn):
    """A partially-resolvable attachment must NOT spawn: a specialist
    worker missing half its pinned context runs blind. Mirrors the CLI
    preload contract (unknown names hard-fail even when mixed)."""
    _spawn, calls = spy_spawn
    tid = _seed_legacy_card(conn, skills=[VALID_SKILL, "ghost-skill"])

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == [(tid, "unknown_skill")]
    assert calls == []


def test_dispatch_null_skills_lane_unaffected(conn, spy_spawn):
    """Cards with no skills attachment dispatch normally — the gate must
    never disturb the default no-preload lane."""
    _spawn, calls = spy_spawn
    tid = kb.create_task(conn, title="no skills", assignee="operator")

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == []
    assert calls == [tid]


def test_resolve_worker_skills_reason_codes(kanban_home):
    """Direct contract check on the classifier used by the gate."""
    assert kb._resolve_worker_skills(None) == (None, None)
    assert kb._resolve_worker_skills([]) == (None, None)
    assert kb._resolve_worker_skills([VALID_SKILL]) == ([VALID_SKILL], None)
    reason = kb._resolve_worker_skills(["operator"])[1]
    assert reason == "unknown_skill"


# ---------------------------------------------------------------------------
# Review lane: same preflight contract, plus the mandatory sdlc-review skill
# ---------------------------------------------------------------------------

def _make_task_capturing_spy(monkeypatch):
    """Spy that records (task_id, task.skills) for every spawn attempt."""
    seen: list[tuple[str, list]] = []

    def _spawn(task, workspace_path, board=None):
        seen.append((task.id, list(task.skills or [])))
        return 424242

    monkeypatch.setattr(kb, "_memory_pressure_level", lambda: "unknown")
    monkeypatch.setattr(kb, "resolve_workspace",
                        lambda claimed, board=None: "/tmp/kanban-skill-test-ws")
    monkeypatch.setattr("hermes_cli.profiles.profile_exists",
                        lambda name: True)
    return _spawn, seen


def _seed_review_card(conn, *, skills, assignee="reviewer") -> str:
    """Insert a card directly in 'review' (bypasses create_task defaults),
    simulating a legacy/imported review-lane card."""
    tid = kb.create_task(conn, title="review lane card", assignee=assignee)
    payload = json.dumps(skills) if skills else None
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET status = 'review', skills = ? WHERE id = ?",
            (payload, tid),
        )
    return tid


def test_review_lane_quarantines_unknown_skill_before_spawn(
    conn, monkeypatch,
):
    _spawn, seen = _make_task_capturing_spy(monkeypatch)
    tid = _seed_review_card(conn, skills=["operator"])

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == [(tid, "unknown_skill")]
    assert seen == [], "reviewer must never spawn for unresolvable skills"
    row = _task_row(conn, tid)
    assert row["status"] == "blocked"
    assert row["block_kind"] == "capability"
    assert row["consecutive_failures"] == 0


def test_review_lane_valid_skills_spawn_with_mandatory_sdlc_review(
    conn, monkeypatch,
):
    """Valid review cards still spawn AND the dispatcher's mandatory
    sdlc-review preload must itself pass the same registry check."""
    _spawn, seen = _make_task_capturing_spy(monkeypatch)
    tid = _seed_review_card(conn, skills=[VALID_SKILL])

    result = kb.dispatch_once(conn, spawn_fn=_spawn)

    assert result.skill_quarantined == []
    assert len(seen) == 1 and seen[0][0] == tid
    assert "sdlc-review" in seen[0][1], (
        "dispatcher must force-load sdlc-review onto spawned reviewers"
    )

