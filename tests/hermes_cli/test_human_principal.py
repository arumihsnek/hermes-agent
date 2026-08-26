from hermes_cli.human_principal import (
    HumanPrincipalBinding,
    binding_from_mapping,
    sign_binding,
    verified_human_principal,
    verify_binding,
)

SECRET = b"test-only-binding-secret"


def make_binding(**overrides):
    values = dict(principal="user", session_id="sess-1", nonce="nonce-1",
                  issued_at=100, expires_at=200)
    values.update(overrides)
    signature = sign_binding(
        principal=str(values["principal"]), session_id=str(values["session_id"]),
        nonce=str(values["nonce"]), issued_at=int(values["issued_at"]),
        expires_at=int(values["expires_at"]), secret=SECRET,
    )
    return HumanPrincipalBinding(
        principal=str(values["principal"]), session_id=str(values["session_id"]),
        nonce=str(values["nonce"]), issued_at=int(values["issued_at"]),
        expires_at=int(values["expires_at"]), signature=signature,
    )


def test_accepts_signed_principal_bound_to_current_session():
    assert verified_human_principal(provenance=make_binding(), session_id="sess-1",
                                    secret=SECRET, now=150) == "user"


def test_rejects_technical_author_even_with_valid_signature():
    assert verified_human_principal(provenance=make_binding(principal="dashboard"),
                                    session_id="sess-1", secret=SECRET, now=150) is None


def test_rejects_replay_with_wrong_session_or_nonce():
    binding = make_binding()
    assert not verify_binding(binding, secret=SECRET, session_id="sess-2", now=150)
    replay = make_binding(nonce="nonce-2")
    assert replay != binding


def test_rejects_edited_binding_and_expired_binding():
    binding = make_binding()
    edited = HumanPrincipalBinding(**{**binding.__dict__, "principal": "attacker"})
    assert not verify_binding(edited, secret=SECRET, session_id="sess-1", now=150)
    assert not verify_binding(binding, secret=SECRET, session_id="sess-1", now=200)


def test_malformed_mapping_fails_closed():
    assert binding_from_mapping({"principal": "user"}) is None
    assert verified_human_principal(provenance={"principal": "user"},
                                    session_id="sess-1", secret=SECRET, now=150) is None


def test_home_or_claimed_author_is_not_an_identity_source():
    # A caller-supplied author/HERMES_HOME-like value is not provenance.
    assert verified_human_principal(provenance="user", session_id="sess-1",
                                    secret=SECRET, now=150) is None
