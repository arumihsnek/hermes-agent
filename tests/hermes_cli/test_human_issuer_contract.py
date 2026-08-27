from types import SimpleNamespace

from hermes_cli.human_gate_registry import get_gate
from hermes_cli.human_principal import canonical_session_id


def test_canonical_session_id_uses_full_sha256_vector_and_ignores_mutable_fields():
    session = SimpleNamespace(
        provider="github",
        user_id="123",
        org_id="org-acme",
        email="changed@example.invalid",
        display_name="Changed",
        access_token="must-not-be-used",
    )

    assert canonical_session_id(session) == (
        "9bb18c6e35474bd5e13a315671305fa9e9f020190fd681b186ecc9d1b89546a9"
    )
    assert len(canonical_session_id(session)) == 64


def test_canonical_session_id_fails_closed_without_provider_or_user():
    assert canonical_session_id(SimpleNamespace(provider="", user_id="u", org_id="o")) == ""
    assert canonical_session_id(SimpleNamespace(provider="github", user_id="", org_id="o")) == ""


def test_only_typed_registry_entry_can_make_g4_signable():
    gate = get_gate("t_d0f4f67e")

    assert gate is not None
    assert gate.task_id == "t_d0f4f67e"
    assert gate.board == "hermes-chatgpt-mcp"
    assert gate.nonce == "mcp-manage-write-g4-t_0a6b1b7f-20260826T1535Z-"
    assert gate.candidate_sha == "99128e67d75502bcd4a375c856b47c969dfafc28"
    assert gate.manifest_sha == "67404b12359cd65bd05fe7b940391015aa4b8d4e"
    assert gate.wheel_sha == "636302937e454ff636f96dfe42166d16e1b31cd60fb21c440bd1d457db28e1c3"
    assert gate.package == "hermes_chatgpt_mcp"


def test_unknown_task_is_not_an_issuer_target_even_if_its_body_has_nonce_text():
    assert get_gate("t_synthetic_body_nonce") is None
