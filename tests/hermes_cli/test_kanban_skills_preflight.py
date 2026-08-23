"""Regression tests for the pre-spawn skills gate (#kanban-skill-integrity-20260822).

Live incident: cards were created with ``assignee="operator"`` AND
``skills=["operator"]`` — the agent echoed the assignee ROLE back as a
skill bundle. Every worker boot died at CLI startup with
``Unknown skill(s): operator`` (Phase-S runs 948/949/951/952), burning
the retry budget and tripping gave_up before any task logic ran.

Contract enforced here:
  * roles/profiles are never implicitly skills (create_task rejects);
  * unknown/disabled skill attachments are quarantined BEFORE spawn with
    a typed reason and WITHOUT consuming retry budget;
  * valid registered skills keep flowing through untouched;
  * ``skills=null`` keeps spawning exactly as before;
  * an EMPTY skill registry leaves the gate inert (isolated fixtures /
    degraded environments must not have every task quarantined).
"""

import json
from pathlib import Path

import pytest

import hermes_cli.config as cfgmod
import hermes_cli.profiles as profmod
import hermes_cli.kanban_db as kb


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Bare HERMES_HOME with its own board DB (empty skill registry)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def dispatcher_env(monkeypatch):
    """Profile + config stubs so dispatch_once can run headless."""
    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setattr(
        cfgmod, "load_config", lambda *args, **kwargs: {"kanban": {}}
    )


def _seed_skill(home: Path, name: str) -> Path:
    skill_dir = home / "skills" / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} fixture skill\n---\n\n"
        f"# {name}\n"
    )
    return skill_dir


def _spawn_recorder(captured):
    def spawn(task, workspace, board=None):
        captured.append(list(task.skills or []))
        return 424242

    return spawn


# ---------------------------------------------------------------------------
# Unit: _resolve_worker_skills classification
# ---------------------------------------------------------------------------


def test_resolve_null_and_empty_attachments_are_always_valid(isolated_home):
    assert kb._resolve_worker_skills(None) == (None, None)
    assert kb._resolve_worker_skills([]) == (None, None)


def test_resolve_valid_registered_skill_passes_through(isolated_home):
    _seed_skill(isolated_home, "alpha-skill")
    valid, reason = kb._resolve_worker_skills(["alpha-skill"])
    assert reason is None
    assert valid == ["alpha-skill"]


def test_resolve_unknown_skill_is_fail_closed_when_registry_populated(
    isolated_home,
):
    _seed_skill(isolated_home, "alpha-skill")  # registry has content…
    # …but "operator" is a profile/role, not a skill -> typed rejection.
    valid, reason = kb._resolve_worker_skills(["operator"])
    assert valid is None
    assert reason == "unknown_skill"


def test_resolve_mixed_known_unknown_hard_fails_like_cli_preload(
    isolated_home,
):
    _seed_skill(isolated_home, "alpha-skill")
    valid, reason = kb._resolve_worker_skills(["alpha-skill", "ghost"])
    assert valid is None
    assert reason == "unknown_skill"


def test_resolve_all_disabled_skills_quarantine(isolated_home):
    _seed_skill(isolated_home, "alpha-skill")
    (isolated_home / "config.yaml").write_text(
        "skills:\n  disabled:\n    - alpha-skill\n"
    )
    valid, reason = kb._resolve_worker_skills(["alpha-skill"])
    assert valid is None
    assert reason == "disabled_skill"


def test_resolve_empty_registry_leaves_gate_inert(isolated_home):
    # No skills seeded: isolated env resolves nothing, so the gate must
    # NOT quarantine (fail-open) — otherwise every fixture/board with a
    # bare HERMES_HOME would wedge.
    valid, reason = kb._resolve_worker_skills(["totally-unregistered"])
    assert (valid, reason) == (None, None)


# ---------------------------------------------------------------------------
# Intake: role-as-skill rejected at create_task boundary
# ---------------------------------------------------------------------------


def test_create_task_rejects_assignee_echoed_as_skill(isolated_home):
    conn = kb.connect()
    try:
        with pytest.raises(ValueError, match="assignee"):
            kb.create_task(
                conn, title="x", assignee="operator", skills=["operator"]
            )
    finally:
        conn.close()


def test_create_task_assignee_with_no_skills_still_works(isolated_home):
    conn = kb.connect()
    try:
        tid = kb.create_task(conn, title="x", assignee="operator")
        task = kb.get_task(conn, tid)
        assert task.assignee == "operator"
        assert task.skills is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Dispatch: quarantine happens BEFORE spawn and costs zero retries
# ---------------------------------------------------------------------------


def _make_ready(conn, *, title, assignee="worker", skills=None):
    # create_task auto-promotes to 'ready' when there are no parents.
    tid = kb.create_task(
        conn, title=title, assignee=assignee, skills=skills,
    )
    return tid


def _poison_existing_card(conn, tid: str, names: list[str]) -> None:
    """Attach an invalid skills payload to an EXISTING card.

    Mirrors the live incident: cards created before the intake guard
    existed already carried ``skills=["operator"]``. The dispatch-side
    gate must catch those regardless of how the attachment got there.
    """
    conn.execute(
        "UPDATE tasks SET skills = ? WHERE id = ?",
        (json.dumps(names), tid),
    )


def test_dispatch_quarantines_invalid_skills_before_spawn(
    isolated_home, dispatcher_env,
):
    _seed_skill(isolated_home, "alpha-skill")  # populated registry
    captured = []
    with kb.connect() as conn:
        tid = _make_ready(conn, title="doomed", assignee="operator")
        _poison_existing_card(conn, tid, ["operator"])
        result = kb.dispatch_once(conn, spawn_fn=_spawn_recorder(captured))

        assert captured == [], "worker must never spawn for invalid skills"
        assert (tid, "unknown_skill") in result.skill_quarantined
        assert result.spawned == []

        row = dict(
            conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        )
        assert row["status"] == "blocked"
        assert row["block_kind"] == "capability"
        assert row["consecutive_failures"] == 0, (
            "deterministic misconfiguration must not consume retry budget"
        )
        kinds = [
            r["kind"]
            for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (tid,)
            )
        ]
        assert "skill_quarantined" in kinds
        payload = json.loads(
            conn.execute(
                "SELECT payload FROM task_events WHERE task_id = ? "
                "AND kind = 'skill_quarantined'",
                (tid,),
            ).fetchone()[0]
        )
        assert payload["retry_budget_consumed"] is False


def test_dispatch_valid_registered_skill_flows_through_to_worker(
    isolated_home, dispatcher_env,
):
    _seed_skill(isolated_home, "alpha-skill")
    captured = []
    with kb.connect() as conn:
        tid = _make_ready(
            conn, title="specialist", assignee="worker",
            skills=["alpha-skill"],
        )
        result = kb.dispatch_once(conn, spawn_fn=_spawn_recorder(captured))

    assert [t[0] for t in result.spawned] == [tid]
    assert captured == [["alpha-skill"]]


def test_dispatch_null_skills_spawns_without_any_skill_flag(
    isolated_home, dispatcher_env,
):
    captured = []
    with kb.connect() as conn:
        tid = _make_ready(conn, title="plain", assignee="worker")
        result = kb.dispatch_once(conn, spawn_fn=_spawn_recorder(captured))

    assert [t[0] for t in result.spawned] == [tid]
    assert captured == [[]], "skills=null workers must load default skills only"


def test_quarantined_task_never_burns_retries_across_ticks(
    isolated_home, dispatcher_env,
):
    """The old failure mode: two ticks -> two crashes -> gave_up. Now the
    first tick quarantines deterministically and later ticks are silent."""
    _seed_skill(isolated_home, "alpha-skill")
    captured = []
    with kb.connect() as conn:
        tid = _make_ready(conn, title="doomed", assignee="operator")
        _poison_existing_card(conn, tid, ["operator"])
        first = kb.dispatch_once(conn, spawn_fn=_spawn_recorder(captured))
        second = kb.dispatch_once(conn, spawn_fn=_spawn_recorder(captured))

    assert captured == []  # zero spawns across both ticks
    assert first.skill_quarantined  # deterministic typed rejection
    with kb.connect() as conn:
        row = dict(
            conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        )
        kinds = [
            r["kind"]
            for r in conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ?", (tid,)
            )
        ]
    assert row["consecutive_failures"] == 0, (
        "no tick may consume retry budget for this misconfiguration"
    )
    assert not ({"crashed", "spawn_failed", "gave_up"} & set(kinds)), (
        f"bootstrap-failure events must never appear, got {kinds}"
    )
