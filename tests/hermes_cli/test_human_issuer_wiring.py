from pathlib import Path


def test_issuer_is_registered_between_dashboard_auth_and_plugin_gate():
    source = Path("hermes_cli/web_server.py").read_text()

    issuer = source.index("async def _human_principal_issuer(")
    auth = source.index("async def _dashboard_auth_gate(")
    plugin_gate = source.index("async def _plugin_api_runtime_gate(")

    assert plugin_gate < issuer < auth
    assert "human_principal_issuer_middleware" in source[issuer:auth]


def test_issuer_module_is_not_registered_as_a_public_or_bearer_route():
    source = Path("hermes_cli/web_server.py").read_text()
    assert "@app.get(\"/human_principal" not in source
    assert "@app.post(\"/human_principal" not in source
    assert "TokenPrincipal" not in source[source.index("async def _human_principal_issuer("):]
