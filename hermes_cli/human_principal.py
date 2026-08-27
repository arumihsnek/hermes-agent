"""Authenticated human-principal bindings for human-gate decisions.

This module deliberately does not infer identity from ``HERMES_HOME`` or from
an author string.  A caller must present a signed, session-bound binding that
was issued by the authenticated surface.  Technical authors (dashboard,
default, workers, and integrations) are never principals.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional

TECHNICAL_PRINCIPALS = frozenset({
    "default", "dashboard", "kanban-webui", "chatgpt_mcp", "worker",
})
TECHNICAL_PRINCIPALS_CASEFOLD = frozenset(
    principal.casefold() for principal in TECHNICAL_PRINCIPALS
)


def canonical_session_id(session) -> str:
    """Return the stable non-secret identity for an authenticated session.

    Only provider, user ID, and organization ID participate in the binding.
    Token and presentation fields are intentionally excluded so refreshes and
    profile changes cannot silently change the HMAC session boundary.
    """
    try:
        provider = str(getattr(session, "provider", "") or "")
        user_id = str(getattr(session, "user_id", "") or "")
        org_id = str(getattr(session, "org_id", "") or "")
    except Exception:
        return ""
    if not provider or not user_id:
        return ""
    raw = f"{provider}\x00{user_id}\x00{org_id}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class HumanPrincipalBinding:
    principal: str
    session_id: str
    nonce: str
    issued_at: int
    expires_at: int
    signature: str


def _payload(principal: str, session_id: str, nonce: str,
             issued_at: int, expires_at: int) -> bytes:
    return json.dumps(
        {"expires_at": int(expires_at), "issued_at": int(issued_at),
         "nonce": nonce, "principal": principal, "session_id": session_id},
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")


def sign_binding(*, principal: str, session_id: str, nonce: str,
                 issued_at: int, expires_at: int, secret: bytes) -> str:
    """Create the detached HMAC signature used by an auth/session issuer."""
    if not secret:
        raise ValueError("binding secret is required")
    return hmac.new(secret, _payload(principal, session_id, nonce,
                                      issued_at, expires_at), hashlib.sha256).hexdigest()


def verify_binding(binding: HumanPrincipalBinding, *, secret: bytes,
                    session_id: str, now: Optional[int] = None) -> bool:
    """Verify authenticity, session binding, lifetime, and principal policy."""
    now = int(time.time()) if now is None else int(now)
    principal = binding.principal.strip()
    if (not secret or not principal
            or principal.casefold() in TECHNICAL_PRINCIPALS_CASEFOLD
            or not binding.session_id or binding.session_id != session_id
            or not binding.nonce or binding.issued_at > now
            or binding.expires_at <= now or binding.expires_at <= binding.issued_at):
        return False
    expected = sign_binding(principal=principal, session_id=binding.session_id,
                            nonce=binding.nonce, issued_at=binding.issued_at,
                            expires_at=binding.expires_at, secret=secret)
    return hmac.compare_digest(expected, binding.signature)


def binding_from_mapping(value: Mapping[str, Any]) -> Optional[HumanPrincipalBinding]:
    """Parse a middleware-provided binding; malformed input fails closed."""
    try:
        return HumanPrincipalBinding(
            principal=str(value["principal"]), session_id=str(value["session_id"]),
            nonce=str(value["nonce"]), issued_at=int(value["issued_at"]),
            expires_at=int(value["expires_at"]), signature=str(value["signature"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def verified_human_principal(*, provenance: Any, session_id: str,
                             secret: bytes, now: Optional[int] = None) -> Optional[str]:
    """Return a principal only for an authenticated, verified binding.

    ``provenance`` is intentionally supplied by the authenticated middleware,
    never by a request body.  It may be a binding dataclass or a mapping.
    """
    binding = provenance if isinstance(provenance, HumanPrincipalBinding) else (
        binding_from_mapping(provenance) if isinstance(provenance, Mapping) else None
    )
    if binding is None or not verify_binding(binding, secret=secret,
                                             session_id=session_id, now=now):
        return None
    return binding.principal.strip()
