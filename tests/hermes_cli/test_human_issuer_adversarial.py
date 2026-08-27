from types import SimpleNamespace
from dataclasses import replace

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from hermes_cli.dashboard_auth.human_issuer import (
    human_principal_issuer_middleware,
    issue_human_binding,
)
from hermes_cli.human_principal import (
    TECHNICAL_PRINCIPALS,
    HumanPrincipalBinding,
    sign_binding,
    verified_human_principal,
)


SECRET = b"test-only-binding-secret"
NOW = 1787758600


def make_request(*, task_id="t_d0f4f67e", board="hermes-chatgpt-mcp",
                 headers=None, session=True, token_authenticated=False,
                 auth_required=True):
    app = FastAPI()
    app.state.auth_required = auth_required
    app.state.bound_host = "localhost"
    raw_headers = {"host": "localhost", **(headers or {})}
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": f"/api/plugins/kanban/tasks/{task_id}/comments",
        "raw_path": f"/api/plugins/kanban/tasks/{task_id}/comments".encode(),
        "query_string": f"board={board}".encode(),
        "headers": [(key.lower().encode(), value.encode())
                    for key, value in raw_headers.items()],
        "server": ("localhost", 80),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
        "app": app,
    }
    request = Request(scope)
    if session:
        request.state.session = SimpleNamespace(
            provider="github", user_id="123", org_id="org-acme",
        )
    if token_authenticated:
        request.state.token_authenticated = True
    return request


def test_valid_cookie_session_gets_server_signed_user_binding():
    binding = issue_human_binding(
        make_request(headers={"origin": "http://localhost"}),
        body=" YES ", now=NOW, secret=SECRET,
    )

    assert binding is not None
    assert binding.principal == "user"
    assert binding.session_id == (
        "9bb18c6e35474bd5e13a315671305fa9e9f020190fd681b186ecc9d1b89546a9"
    )
    assert binding.nonce == "mcp-manage-write-g4-t_0a6b1b7f-20260826T1535Z-"
    assert binding.issued_at == NOW
    assert binding.expires_at == NOW + 600


@pytest.mark.parametrize(
    "request_kwargs",
    [
        {"session": False},
        {"token_authenticated": True},
        {"headers": {"authorization": "Bearer opaque"}},
        {"headers": {"origin": "http://evil.test"}},
        {"headers": {"origin": "http://localhost/"}},
        {"headers": {"sec-fetch-site": "cross-site"}},
        {"headers": {"host": "evil.test", "origin": "http://evil.test"}},
        {"board": "other-board"},
        {"task_id": "t_synthetic_body_nonce"},
        {"auth_required": False},
    ],
)
def test_untrusted_or_noninteractive_context_never_gets_a_binding(request_kwargs):
    request = make_request(**request_kwargs)
    binding = issue_human_binding(
        request, body="YES Nonce: mcp-manage-write-g4-t_0a6b1b7f-20260826T1535Z-",
        now=NOW, secret=SECRET,
    )

    assert binding is None
    assert not hasattr(request.state, "human_principal_binding")


@pytest.mark.parametrize("body", ["no", "yes", "YES please", "YES\nNO", ""])
def test_only_exact_yes_is_signable(body):
    request = make_request(headers={"origin": "http://localhost"})

    assert issue_human_binding(request, body=body, now=NOW, secret=SECRET) is None


def test_origin_with_path_is_not_same_origin_header():
    request = make_request(headers={"origin": "http://localhost/"})

    assert issue_human_binding(request, body="YES", now=NOW, secret=SECRET) is None


def test_origin_port_mismatch_is_not_same_origin_header():
    request = make_request(headers={"origin": "http://localhost:8000"})

    assert issue_human_binding(request, body="YES", now=NOW, secret=SECRET) is None


def test_binding_ttl_is_capped_by_gate_window_without_grace_period():
    gate_end_minus_ten = 1787844890
    binding = issue_human_binding(
        make_request(headers={"origin": "http://localhost"}),
        body="YES", now=gate_end_minus_ten, secret=SECRET,
    )

    assert binding is not None
    assert binding.expires_at == 1787844900


def test_gate_window_end_is_not_signable():
    assert issue_human_binding(
        make_request(headers={"origin": "http://localhost"}),
        body="YES", now=1787844900, secret=SECRET,
    ) is None


def test_all_technical_principals_are_rejected_even_with_valid_hmac():
    for principal in TECHNICAL_PRINCIPALS:
        signature = sign_binding(
            principal=principal,
            session_id="sess-1",
            nonce="nonce-1",
            issued_at=100,
            expires_at=200,
            secret=SECRET,
        )
        binding = HumanPrincipalBinding(
            principal=principal,
            session_id="sess-1",
            nonce="nonce-1",
            issued_at=100,
            expires_at=200,
            signature=signature,
        )
        assert verified_human_principal(
            provenance=binding, session_id="sess-1", secret=SECRET, now=150,
        ) is None


@pytest.mark.parametrize("principal", ["Dashboard", "DEFAULT", "Worker", "CHATGPT_MCP"])
def test_case_variant_technical_principals_are_rejected(principal):
    signature = sign_binding(
        principal=principal,
        session_id="sess-case",
        nonce="nonce-case",
        issued_at=100,
        expires_at=200,
        secret=SECRET,
    )
    binding = HumanPrincipalBinding(
        principal=principal,
        session_id="sess-case",
        nonce="nonce-case",
        issued_at=100,
        expires_at=200,
        signature=signature,
    )

    assert verified_human_principal(
        provenance=binding, session_id="sess-case", secret=SECRET, now=150,
    ) is None


def test_one_bit_signature_tamper_is_rejected():
    binding = issue_human_binding(
        make_request(headers={"origin": "http://localhost"}),
        body="YES", now=NOW, secret=SECRET,
    )
    tampered = replace(
        binding,
        signature=("0" if binding.signature[0] != "0" else "1") + binding.signature[1:],
    )

    assert verified_human_principal(
        provenance=tampered,
        session_id=binding.session_id,
        secret=SECRET,
        now=NOW + 1,
    ) is None


def test_rejection_does_not_log_secret_signature_or_session_id(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    issue_human_binding(
        make_request(headers={"origin": "http://evil.test"}),
        body="YES",
        now=NOW,
        secret=SECRET,
    )

    assert SECRET.decode() not in caplog.text
    assert "9bb18c6e35474bd5e13a315671305fa9e9f020190fd681b186ecc9d1b89546a9" not in caplog.text


def test_middleware_attaches_binding_only_after_json_yes(monkeypatch):
    request = make_request(headers={"origin": "http://localhost"})
    request._body = b'{"body":" YES ","author":"attacker"}'
    monkeypatch.setenv("HERMES_HUMAN_BINDING_SECRET", SECRET.decode())
    captured = {}

    async def call_next(received):
        captured["binding"] = getattr(received.state, "human_principal_binding", None)
        captured["session_id"] = getattr(received.state, "human_session_id", None)
        return object()

    import asyncio
    asyncio.run(human_principal_issuer_middleware(request, call_next))

    assert captured["binding"] is not None
    assert captured["binding"].principal == "user"
    assert captured["session_id"] == captured["binding"].session_id


def test_middleware_does_not_attach_for_bearer_even_with_session(monkeypatch):
    request = make_request(
        headers={"origin": "http://localhost", "authorization": "Bearer opaque"}
    )
    request._body = b'{"body":"YES","author":"user"}'
    monkeypatch.setenv("HERMES_HUMAN_BINDING_SECRET", SECRET.decode())
    captured = {}

    async def call_next(received):
        captured["binding"] = getattr(received.state, "human_principal_binding", None)
        return object()

    import asyncio
    asyncio.run(human_principal_issuer_middleware(request, call_next))

    assert captured["binding"] is None
