import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest
import time

from hermes_cli import kanban_db as kb
from hermes_cli.human_gate_registry import get_gate
from hermes_cli.human_gate_resolver import (
    consume_human_gate_binding,
    consume_human_gate_binding_for_board,
    write_receipt_marker,
)
from hermes_cli.human_principal import HumanPrincipalBinding, sign_binding


SECRET = b"test-only-binding-secret"
NOW = int(time.time())


def make_binding(*, session_id="9bb18c6e35474bd5e13a315671305fa9e9f020190fd681b186ecc9d1b89546a9"):
    gate = get_gate("t_d0f4f67e")
    signature = sign_binding(
        principal="user",
        session_id=session_id,
        nonce=gate.nonce,
        issued_at=NOW,
        expires_at=NOW + 600,
        secret=SECRET,
    )
    return HumanPrincipalBinding(
        principal="user",
        session_id=session_id,
        nonce=gate.nonce,
        issued_at=NOW,
        expires_at=NOW + 600,
        signature=signature,
    )


def make_board(tmp_path):
    conn = kb.connect(db_path=tmp_path / "board.db")
    kb.create_task(
        conn,
        title="isolated synthetic gate",
        created_by="test",
    )
    conn.execute(
        "INSERT INTO tasks (id, title, status, created_at, workspace_kind) "
        "VALUES (?, ?, 'ready', ?, 'scratch')",
        ("t_d0f4f67e", "synthetic G4", NOW),
    )
    conn.commit()
    return conn


def test_comment_and_human_binding_are_durable_and_linked(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")

    comment_id = kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )

    row = conn.execute(
        "SELECT comment_id, task_id, board, principal, session_id, nonce, "
        "candidate_sha, manifest_sha, wheel_sha, package, issued_at, expires_at "
        "FROM human_gate_bindings WHERE comment_id = ?",
        (comment_id,),
    ).fetchone()
    assert tuple(row) == (
        comment_id,
        "t_d0f4f67e",
        "hermes-chatgpt-mcp",
        "user",
        make_binding().session_id,
        gate.nonce,
        gate.candidate_sha,
        gate.manifest_sha,
        gate.wheel_sha,
        gate.package,
        NOW,
        NOW + 600,
    )


def test_resolver_consumes_earliest_binding_once(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )

    receipt = consume_human_gate_binding(
        conn, gate=gate, secret=SECRET, now=NOW + 1,
    )
    assert receipt is not None
    assert receipt.task_id == "t_d0f4f67e"
    assert receipt.board == "hermes-chatgpt-mcp"
    assert consume_human_gate_binding(
        conn, gate=gate, secret=SECRET, now=NOW + 1,
    ) is None

    row = conn.execute(
        "SELECT consumed_at, receipt_id FROM human_gate_bindings"
    ).fetchone()
    assert row[0] == NOW + 1
    assert row[1] == receipt.receipt_id


def test_board_resolver_opens_the_gate_board_connection(monkeypatch, tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )
    conn.close()
    seen = {}

    @contextmanager
    def canonical_connection(*, board=None):
        seen["board"] = board
        local = kb.connect(db_path=tmp_path / "board.db")
        try:
            yield local
        finally:
            local.close()

    monkeypatch.setattr(kb, "connect_closing", canonical_connection)
    receipt = consume_human_gate_binding_for_board(
        gate=gate, secret=SECRET, now=NOW + 1,
    )

    assert receipt is not None
    assert seen["board"] == "hermes-chatgpt-mcp"


def test_wrong_secret_or_edited_comment_cannot_consume(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    comment_id = kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )
    conn.execute("UPDATE task_comments SET body = 'YES edited' WHERE id = ?", (comment_id,))
    conn.commit()

    assert consume_human_gate_binding(
        conn, gate=gate, secret=b"wrong-secret", now=NOW + 1,
    ) is None
    assert conn.execute(
        "SELECT consumed_at FROM human_gate_bindings"
    ).fetchone()[0] is None


def test_wrong_candidate_metadata_and_future_issued_at_cannot_consume(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    binding = make_binding()
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=binding,
        human_gate=gate,
    )

    assert consume_human_gate_binding(
        conn,
        gate=replace(gate, candidate_sha="wrong-candidate"),
        secret=SECRET,
        now=NOW + 1,
    ) is None

    conn.execute("DELETE FROM human_gate_bindings")
    conn.execute("DELETE FROM task_comments")
    future_issued_at = NOW + 100
    future_signature = sign_binding(
        principal="user",
        session_id=binding.session_id,
        nonce=gate.nonce,
        issued_at=future_issued_at,
        expires_at=future_issued_at + 100,
        secret=SECRET,
    )
    future_binding = replace(
        binding,
        issued_at=future_issued_at,
        expires_at=future_issued_at + 100,
        signature=future_signature,
    )
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=future_binding,
        human_gate=gate,
    )
    assert consume_human_gate_binding(
        conn, gate=gate, secret=SECRET, now=NOW + 1,
    ) is None


def test_two_concurrent_consumers_produce_one_receipt(tmp_path):
    db_path = tmp_path / "race.db"
    conn = kb.connect(db_path=db_path)
    gate = get_gate("t_d0f4f67e")
    conn.execute(
        "INSERT INTO tasks (id, title, status, created_at, workspace_kind) "
        "VALUES (?, ?, 'ready', ?, 'scratch')",
        ("t_d0f4f67e", "synthetic G4", NOW),
    )
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )
    conn.close()

    barrier = threading.Barrier(2)
    receipts = []
    errors = []

    def consume():
        local = kb.connect(db_path=db_path)
        try:
            barrier.wait(timeout=5)
            receipts.append(
                consume_human_gate_binding(
                    local, gate=gate, secret=SECRET, now=NOW + 1,
                )
            )
        except Exception as exc:  # surfaced by the assertion below
            errors.append(exc)
        finally:
            local.close()

    threads = [threading.Thread(target=consume) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert not errors
    assert sum(receipt is not None for receipt in receipts) == 1


def test_same_session_yes_flood_is_rejected_by_gate_one_shot_before_rate_limit(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    binding = make_binding()
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=binding,
        human_gate=gate,
    )

    with pytest.raises(ValueError, match="already exists"):
        kb.add_comment(
            conn,
            "t_d0f4f67e",
            author="user",
            body="YES",
            human_binding=binding,
            human_gate=gate,
        )

    assert conn.execute("SELECT COUNT(*) FROM human_gate_bindings").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM task_comments").fetchone()[0] == 1


def test_gate_is_one_shot_and_rejects_second_binding_after_consumption(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    binding = make_binding()
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=binding,
        human_gate=gate,
    )
    assert consume_human_gate_binding(
        conn, gate=gate, secret=SECRET, now=NOW + 1,
    ) is not None

    with pytest.raises(ValueError, match="already consumed"):
        kb.add_comment(
            conn,
            "t_d0f4f67e",
            author="user",
            body="YES",
            human_binding=replace(binding, session_id="other-session"),
            human_gate=gate,
        )

    assert conn.execute("SELECT COUNT(*) FROM human_gate_bindings").fetchone()[0] == 1


def test_spaced_yes_flood_cannot_create_second_binding(tmp_path, monkeypatch):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    clock = [NOW]
    monkeypatch.setattr(kb.time, "time", lambda: clock[0])
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )
    clock[0] = NOW + 3

    with pytest.raises(ValueError, match="already exists"):
        kb.add_comment(
            conn,
            "t_d0f4f67e",
            author="user",
            body="YES",
            human_binding=make_binding(session_id="spaced-session"),
            human_gate=gate,
        )

    assert conn.execute("SELECT COUNT(*) FROM human_gate_bindings").fetchone()[0] == 1


def test_concurrent_double_submit_creates_one_binding(tmp_path):
    db_path = tmp_path / "double-submit.db"
    setup = kb.connect(db_path=db_path)
    gate = get_gate("t_d0f4f67e")
    setup.execute(
        "INSERT INTO tasks (id, title, status, created_at, workspace_kind) "
        "VALUES (?, ?, 'ready', ?, 'scratch')",
        ("t_d0f4f67e", "synthetic G4", NOW),
    )
    setup.commit()
    setup.close()

    barrier = threading.Barrier(2)
    successes = []
    errors = []

    def submit(session_id):
        local = kb.connect(db_path=db_path)
        try:
            barrier.wait(timeout=5)
            successes.append(
                kb.add_comment(
                    local,
                    "t_d0f4f67e",
                    author="user",
                    body="YES",
                    human_binding=make_binding(session_id=session_id),
                    human_gate=gate,
                )
            )
        except ValueError as exc:
            errors.append(exc)
        finally:
            local.close()

    threads = [
        threading.Thread(target=submit, args=("submitter-a",)),
        threading.Thread(target=submit, args=("submitter-b",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert len(successes) == 1
    assert len(errors) == 1
    verify = kb.connect(db_path=db_path)
    assert verify.execute("SELECT COUNT(*) FROM human_gate_bindings").fetchone()[0] == 1
    assert verify.execute("SELECT COUNT(*) FROM task_comments").fetchone()[0] == 1
    verify.close()


def test_receipt_marker_is_exclusive_and_contains_no_binding_secret(tmp_path):
    conn = make_board(tmp_path)
    gate = get_gate("t_d0f4f67e")
    kb.add_comment(
        conn,
        "t_d0f4f67e",
        author="user",
        body="YES",
        human_binding=make_binding(),
        human_gate=gate,
    )
    receipt = consume_human_gate_binding(
        conn, gate=gate, secret=SECRET, now=NOW + 1,
    )

    marker = write_receipt_marker(receipt, tmp_path / "markers")
    assert marker.exists()
    assert SECRET.decode() not in marker.read_text()
    assert "session_id" not in marker.read_text()
    with pytest.raises(FileExistsError):
        write_receipt_marker(receipt, tmp_path / "markers")


def test_dashboard_comment_consumer_persists_verified_provenance_not_payload_author(
    tmp_path, monkeypatch
):
    from plugins.kanban.dashboard import plugin_api

    db_path = tmp_path / "plugin.db"
    setup = kb.connect(db_path=db_path)
    gate = get_gate("t_d0f4f67e")
    setup.execute(
        "INSERT INTO tasks (id, title, status, created_at, workspace_kind) "
        "VALUES (?, ?, 'ready', ?, 'scratch')",
        ("t_d0f4f67e", "synthetic G4", NOW),
    )
    setup.commit()
    setup.close()

    monkeypatch.setattr(
        plugin_api,
        "_conn",
        lambda board=None: kb.connect(db_path=db_path),
    )
    monkeypatch.setattr(plugin_api, "_resolve_board", lambda board: board)
    request = SimpleNamespace(
        state=SimpleNamespace(
            human_principal_binding=make_binding(),
            human_session_id=make_binding().session_id,
        )
    )
    monkeypatch.setenv("HERMES_HUMAN_BINDING_SECRET", SECRET.decode())

    response = plugin_api.add_comment(
        "t_d0f4f67e",
        plugin_api.CommentBody(body="YES", author="attacker"),
        request,
        board="hermes-chatgpt-mcp",
    )

    assert response["author"] == "user"
    assert response["comment_id"] > 0
    verify = kb.connect(db_path=db_path)
    assert tuple(verify.execute(
        "SELECT comment_id, principal FROM human_gate_bindings"
    ).fetchone()) == (response["comment_id"], "user")
