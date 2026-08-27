"""Bounded human-principal issuer for authenticated dashboard comments.

This module is intentionally a narrow transport seam.  It never accepts
identity, gate metadata, or a session identifier from the request body.  The
only signable target is a task present in the reviewed gate registry, reached
through an interactive cookie session after the normal auth middleware.
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Awaitable, Callable, Optional
from urllib.parse import unquote, urlsplit

from fastapi import Request
from fastapi.responses import Response

from hermes_cli import kanban_db
from hermes_cli.human_gate_registry import get_gate
from hermes_cli.human_principal import (
    HumanPrincipalBinding,
    canonical_session_id,
    sign_binding,
)

_COMMENT_ROUTE = re.compile(r"^/api/plugins/kanban/tasks/([^/]+)/comments$")
MAX_BINDING_TTL_SECONDS = 600


def _task_id_for_request(request: Request) -> Optional[str]:
    match = _COMMENT_ROUTE.fullmatch(request.url.path)
    if not match:
        return None
    task_id = unquote(match.group(1)).strip()
    return task_id or None


def _request_board(request: Request) -> Optional[str]:
    raw = request.query_params.get("board")
    try:
        return kanban_db._normalize_board_slug(
            raw if raw not in (None, "") else kanban_db.get_current_board()
        )
    except (TypeError, ValueError):
        return None


def _host_is_valid(request: Request) -> bool:
    """Repeat the already-installed Host predicate before signing.

    The issuer is registered inside the auth chain, before the host middleware
    in Starlette's execution order.  Rechecking here prevents the signing
    decision from depending on middleware ordering.
    """
    host = request.headers.get("host", "").strip()
    bound_host = getattr(request.app.state, "bound_host", None)
    if not host or not bound_host:
        return False
    try:
        from hermes_cli.web_server import _is_accepted_host

        return bool(_is_accepted_host(host, bound_host))
    except Exception:
        return False


def _origin_is_valid(request: Request) -> bool:
    host = request.headers.get("host", "").strip()
    origin = request.headers.get("origin")
    if not host:
        return False
    if origin is None:
        # SameSite=Lax, HttpOnly, Secure cookies and the validated Host header
        # cover the browser path when a browser omits Origin.
        return True
    parts = urlsplit(origin.strip())
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path != ""
        or parts.query
        or parts.fragment
    ):
        return False
    try:
        origin_host = parts.hostname.lower()
        origin_port = parts.port
    except ValueError:
        return False
    expected = f"{request.url.scheme}://{host.lower()}"
    if origin_port is not None:
        expected = f"{expected.rsplit(':', 1)[0] if ':' in host else expected}:{origin_port}"
    return f"{parts.scheme}://{origin_host}{':' + str(origin_port) if origin_port is not None else ''}" == expected


def _csrf_violation(request: Request) -> bool:
    fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
    return fetch_site == "cross-site" or not _host_is_valid(request) or not _origin_is_valid(request)


def _body_is_exact_yes(body: str) -> bool:
    return isinstance(body, str) and body.strip() == "YES"


def issue_human_binding(
    request: Request,
    *,
    body: str,
    now: Optional[int] = None,
    secret: bytes,
) -> Optional[HumanPrincipalBinding]:
    """Issue one short-lived binding or return ``None`` fail-closed.

    ``body`` is consulted only for the exact decision token.  It is never a
    source for nonce, candidate, package, board, or principal metadata.
    """
    if not getattr(request.app.state, "auth_required", False):
        return None
    if request.method.upper() != "POST" or not _body_is_exact_yes(body):
        return None
    if getattr(request.state, "token_authenticated", False):
        return None
    # Any Authorization header is the non-interactive bearer path, including a
    # native bearer that the session gate also knows how to verify.
    if request.headers.get("authorization"):
        return None
    if _csrf_violation(request):
        return None

    task_id = _task_id_for_request(request)
    gate = get_gate(task_id) if task_id else None
    board = _request_board(request)
    if gate is None or board != gate.board:
        return None

    session = getattr(request.state, "session", None)
    if session is None or not secret:
        return None
    session_id = canonical_session_id(session)
    if not session_id:
        return None
    now = int(time.time()) if now is None else int(now)
    if now < gate.window_start or now >= gate.window_end:
        return None
    expires_at = min(now + MAX_BINDING_TTL_SECONDS, gate.window_end)
    if expires_at <= now:
        return None
    signature = sign_binding(
        principal="user",
        session_id=session_id,
        nonce=gate.nonce,
        issued_at=now,
        expires_at=expires_at,
        secret=secret,
    )
    return HumanPrincipalBinding(
        principal="user",
        session_id=session_id,
        nonce=gate.nonce,
        issued_at=now,
        expires_at=expires_at,
        signature=signature,
    )


def _comment_body_from_json(raw: bytes) -> Optional[str]:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    body = value.get("body") if isinstance(value, dict) else None
    return body if isinstance(body, str) else None


async def human_principal_issuer_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Attach a verified binding for the exact dashboard YES comment path."""
    if _task_id_for_request(request) is not None:
        raw = await request.body()
        body = _comment_body_from_json(raw)
        if body is not None:
            secret = os.environ.get("HERMES_HUMAN_BINDING_SECRET", "").encode()
            binding = issue_human_binding(request, body=body, secret=secret)
            if binding is not None:
                task_id = _task_id_for_request(request)
                gate = get_gate(task_id) if task_id else None
                request.state.human_principal_binding = binding
                request.state.human_session_id = binding.session_id
                request.state.human_gate_entry = gate
    return await call_next(request)
