# Human-gate principal identity bridge

The board comment body and `author` JSON field are untrusted. Technical authors
(`default`, `dashboard`, `kanban-webui`, `chatgpt_mcp`, and `worker`) never become
a human principal by aliasing.

An authenticated surface may attach `request.state.human_principal_binding`
and `request.state.human_session_id`. The binding is HMAC-signed over the
principal, session id, nonce, and bounded lifetime; the dashboard route verifies
it and otherwise records the technical author `dashboard`. The signing secret is
provided only by the authenticated issuer as `HERMES_HUMAN_BINDING_SECRET` and
is not enabled or provisioned by this change.

Compatibility:

* Existing CLI/TUI/dashboard callers continue to write their existing technical
  authors and remain fail-closed.
* A CLI or TUI human can use the existing explicit principal profile (`user`)
  until its authenticated session issuer supplies a binding; `HERMES_HOME`
  alone is not evidence.
* Dashboard and miniapp requests use the same route. Only middleware-attached,
  verified session provenance can produce `user`.
* Telegram remains an integration surface: it must attach a gateway-issued,
  session-bound binding; it must not submit `author=user` in a board payload.

This card does not activate OAuth, services, gateway pairing, or retroactively
reinterpret existing comments (including rejected comments 1183 and 1188).
Gate consumption remains the resolver's one-shot, expiry, card, nonce, and
classification contract.
