"""Tests for the optional codex app-server runtime gate.

These are unit tests for the api_mode rewriter and the wire-level transport
module. They do NOT require the `codex` CLI to be installed — that's
covered by a separate live test gated on `codex --version`.
"""

from __future__ import annotations

import pytest

from hermes_cli.runtime_provider import (
    _VALID_API_MODES,
    _maybe_apply_codex_app_server_runtime,
)


class TestApiModeRegistration:
    """The new api_mode must be registered or downstream parsing rejects it."""

    def test_codex_app_server_is_a_valid_api_mode(self) -> None:
        assert "codex_app_server" in _VALID_API_MODES

    def test_existing_api_modes_still_present(self) -> None:
        # Regression guard: don't accidentally delete other api_modes when
        # touching this set.
        for mode in (
            "chat_completions",
            "codex_responses",
            "anthropic_messages",
            "bedrock_converse",
        ):
            assert mode in _VALID_API_MODES


class TestMaybeApplyCodexAppServerRuntime:
    """The opt-in helper that rewrites api_mode → codex_app_server."""

    @pytest.mark.parametrize(
        "model_cfg",
        [
            None,
            {},
            {"openai_runtime": ""},
            {"openai_runtime": "auto"},
            {"openai_runtime": "AUTO"},
            {"other_key": "codex_app_server"},  # wrong key
        ],
    )
    def test_default_off_for_openai(self, model_cfg) -> None:
        """Default behavior is preserved when the flag is unset/auto."""
        got = _maybe_apply_codex_app_server_runtime(
            provider="openai", api_mode="chat_completions", model_cfg=model_cfg
        )
        assert got == "chat_completions"

    def test_opt_in_rewrites_openai(self) -> None:
        got = _maybe_apply_codex_app_server_runtime(
            provider="openai",
            api_mode="chat_completions",
            model_cfg={"openai_runtime": "codex_app_server"},
        )
        assert got == "codex_app_server"



    @pytest.mark.parametrize(
        "provider",
        [
            "anthropic",
            "openrouter",
            "xai",
            "qwen-oauth",
            "opencode-zen",
            "bedrock",
            "",
        ],
    )
    def test_other_providers_never_rerouted(self, provider) -> None:
        """Non-OpenAI providers MUST NOT be rerouted even with the flag set —
        codex's app-server can only run OpenAI/Codex auth flows."""
        got = _maybe_apply_codex_app_server_runtime(
            provider=provider,
            api_mode="anthropic_messages",
            model_cfg={"openai_runtime": "codex_app_server"},
        )
        assert got == "anthropic_messages", (
            f"provider={provider!r} should not be rerouted to codex_app_server"
        )


class TestCodexAppServerModule:
    """Module-surface tests for the JSON-RPC speaker. Don't require codex CLI."""




    def test_check_binary_handles_missing_executable(self) -> None:
        from agent.transports.codex_app_server import check_codex_binary

        ok, msg = check_codex_binary(codex_bin="/nonexistent/codex/binary/path")
        assert ok is False
        assert "not found" in msg.lower() or "no such" in msg.lower()

    def test_codex_error_class_is_runtimeerror(self) -> None:
        from agent.transports.codex_app_server import CodexAppServerError

        err = CodexAppServerError(code=-32600, message="boom")
        assert isinstance(err, RuntimeError)
        assert "boom" in str(err)
        assert "-32600" in str(err)


class TestSpawnEnvIsolation:
    """The codex spawn must NOT rewrite HOME — codex's shell tool spawns
    subprocesses (gh, git, npm, aws, gcloud, ...) that need to find their
    config in the real user $HOME. CODEX_HOME isolates codex's own state,
    HOME stays unchanged.

    OpenClaw hit this footgun (openclaw/openclaw#81562) — they were
    rewriting HOME to a synthetic per-agent dir alongside CODEX_HOME,
    and then `gh auth status` / git config / etc. all broke inside codex
    shell calls. We avoid the same bug by only overlaying CODEX_HOME and
    RUST_LOG on top of os.environ.copy().
    """

    def test_spawn_env_preserves_HOME(self, monkeypatch):
        """The spawn env must contain the parent process's HOME unchanged.
        Verifies via a subprocess-monkey-patch."""
        import subprocess
        from agent.transports import codex_app_server as cas

        captured = {}

        class FakePopen:
            def __init__(self, cmd, *args, **kwargs):
                captured["env"] = kwargs.get("env", {}).copy()
                # Provide minimal Popen surface so __init__ doesn't crash
                # on attribute access during construction.
                self.stdin = None
                self.stdout = None
                self.stderr = None
                self.pid = 1
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", FakePopen)
        monkeypatch.setenv("HOME", "/users/alice")

        client = cas.CodexAppServerClient(codex_bin="codex")
        client._closed = True  # so close() is a no-op

        # The spawn env must have HOME=/users/alice unchanged
        assert captured["env"].get("HOME") == "/users/alice", (
            f"HOME got rewritten in codex spawn env: "
            f"{captured['env'].get('HOME')!r}. Codex's shell tool's "
            "subprocesses (gh, git, aws, npm) need the user's real HOME."
        )

    def test_spawn_env_sets_CODEX_HOME_when_provided(self, monkeypatch):
        """CODEX_HOME isolation must still work — that's the whole point
        of the codex_home arg."""
        import subprocess
        from agent.transports import codex_app_server as cas

        captured = {}

        class FakePopen:
            def __init__(self, cmd, *args, **kwargs):
                captured["env"] = kwargs.get("env", {}).copy()
                self.stdin = None
                self.stdout = None
                self.stderr = None
                self.pid = 1
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", FakePopen)
        monkeypatch.setenv("HOME", "/users/alice")

        client = cas.CodexAppServerClient(
            codex_bin="codex", codex_home="/tmp/profile/codex"
        )
        client._closed = True

        assert captured["env"].get("CODEX_HOME") == "/tmp/profile/codex"
        # And HOME still passes through unchanged
        assert captured["env"].get("HOME") == "/users/alice"

    def test_kanban_worker_adds_only_kanban_writable_root(self, monkeypatch):
        """Codex-runtime Kanban workers need to write board state outside
        their scratch/worktree workspace, but should not fall back to
        danger-full-access. Hermes passes a narrow app-server config override
        for the Kanban root only.
        """
        import subprocess
        from agent.transports import codex_app_server as cas

        captured = {}

        class FakePopen:
            def __init__(self, cmd, *args, **kwargs):
                captured["cmd"] = list(cmd)
                captured["env"] = kwargs.get("env", {}).copy()
                self.stdin = None
                self.stdout = None
                self.stderr = None
                self.pid = 1
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", FakePopen)
        monkeypatch.setenv("HOME", "/users/alice")
        monkeypatch.setenv("HERMES_HOME", "/users/alice/.hermes/profiles/backend-worker")
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_smoke")
        monkeypatch.setenv(
            "HERMES_KANBAN_DB",
            "/users/alice/.hermes/kanban/boards/smoke/kanban.db",
        )

        client = cas.CodexAppServerClient(codex_bin="codex")
        client._closed = True

        cmd = captured["cmd"]
        assert cmd[:2] == ["codex", "app-server"]
        assert 'sandbox_mode="workspace-write"' in cmd
        assert (
            'sandbox_workspace_write.writable_roots=["/users/alice/.hermes/kanban/boards/smoke"]'
            in cmd
        )
        assert "sandbox_workspace_write.network_access=false" in cmd
        assert all("danger" not in part for part in cmd)


class TestSpawnEnvSecretStripping:
    """codex app-server routes its spawn env through hermes_subprocess_env(
    inherit_credentials=True) instead of a raw os.environ.copy().

    codex is a model-driving CLI executor: it legitimately needs LLM provider
    credentials to authenticate, but it must NOT inherit Tier-1 Hermes secrets
    (gateway bot tokens, GitHub/infra auth, dashboard session token) or the
    dynamic-internal secrets (AUXILIARY_*_API_KEY / _BASE_URL side-LLM keys,
    GATEWAY_RELAY_* relay-auth) — a coding subprocess has no use for those and
    a model-controlled action could exfiltrate them. This closes the #29157
    sibling spawn-site gap (copilot_acp_client already routes through the
    helper; codex app-server predated it).
    """

    @staticmethod
    def _capture_spawn_env(monkeypatch):
        import subprocess
        from agent.transports import codex_app_server as cas

        captured = {}

        class FakePopen:
            def __init__(self, cmd, *args, **kwargs):
                captured["env"] = kwargs.get("env", {}).copy()
                self.stdin = None
                self.stdout = None
                self.stderr = None
                self.pid = 1
                self.returncode = None

            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                return 0

            def kill(self):
                pass

        monkeypatch.setattr(subprocess, "Popen", FakePopen)
        client = cas.CodexAppServerClient(codex_bin="codex")
        client._closed = True
        return captured["env"]

    def test_tier1_and_internal_secrets_stripped_from_spawn_env(self, monkeypatch):
        for var, val in {
            "GH_TOKEN": "ghp-secret",
            "TELEGRAM_BOT_TOKEN": "bot-secret",
            "MODAL_TOKEN_SECRET": "modal-secret",
            "HERMES_DASHBOARD_SESSION_TOKEN": "dash-secret",
            "AUXILIARY_VISION_API_KEY": "aux-secret",
            "GATEWAY_RELAY_SECRET": "relay-secret",
            "GATEWAY_RELAY_ID": "relay-id",
            "GATEWAY_RELAY_DELIVERY_KEY": "relay-delivery",
        }.items():
            monkeypatch.setenv(var, val)

        env = self._capture_spawn_env(monkeypatch)
        for var in (
            "GH_TOKEN", "TELEGRAM_BOT_TOKEN", "MODAL_TOKEN_SECRET",
            "HERMES_DASHBOARD_SESSION_TOKEN", "AUXILIARY_VISION_API_KEY",
            "GATEWAY_RELAY_SECRET", "GATEWAY_RELAY_ID", "GATEWAY_RELAY_DELIVERY_KEY",
        ):
            assert var not in env, f"{var} leaked into codex app-server spawn env"

    def test_provider_credentials_still_reach_codex(self, monkeypatch):
        """codex authenticates against the model endpoint — provider keys must
        still flow through (inherit_credentials=True)."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-codex-needs-this")
        env = self._capture_spawn_env(monkeypatch)
        assert env.get("OPENAI_API_KEY") == "sk-codex-needs-this"



# ---------------------------------------------------------------------------
# hermes-tools MCP callback context forwarding (agent/codex_runtime.py)
#
# Codex builds the hermes-tools MCP subprocess env from the static
# config.toml env table, not from the parent env, so the parent turn's
# effective toolset context is forwarded via per-spawn `-c` overrides on
# mcp_servers.hermes-tools.env.<KEY>. These tests pin the boundary helper
# (codex_mcp_context_args) and its wiring into the session client factory.
# ---------------------------------------------------------------------------

class TestCodexMcpContextArgs:
    """agent/codex_runtime.codex_mcp_context_args() builds the `-c` args."""

    def test_forwards_effective_toolsets_from_agent(self, monkeypatch):
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args

        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
        agent = SimpleNamespace(
            enabled_toolsets=["web", "kanban", "skills"],
            disabled_toolsets=None,
        )
        args = codex_mcp_context_args(agent)
        assert (
            'mcp_servers.hermes-tools.env.HERMES_EFFECTIVE_TOOLSETS="web,kanban,skills"'
            in args
        )

    def test_forwards_disabled_toolsets(self, monkeypatch):
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args

        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
        agent = SimpleNamespace(
            enabled_toolsets=["web"],
            disabled_toolsets=["kanban"],
        )
        args = codex_mcp_context_args(agent)
        assert (
            'mcp_servers.hermes-tools.env.HERMES_DISABLED_TOOLSETS="kanban"' in args
        )

    def test_forwards_worker_identity_when_dispatcher_owned(self, monkeypatch):
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args

        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
        monkeypatch.setenv("HERMES_KANBAN_DB", "/tmp/board/kanban.db")
        agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
        args = codex_mcp_context_args(agent)
        assert 'mcp_servers.hermes-tools.env.HERMES_KANBAN_TASK="t_worker"' in args
        assert (
            'mcp_servers.hermes-tools.env.HERMES_KANBAN_DB="/tmp/board/kanban.db"'
            in args
        )

    def test_no_worker_identity_when_not_dispatcher_owned(self, monkeypatch):
        """A cron job fired in-process from a worker must not leak the
        worker's identity across the codex boundary."""
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args
        from agent.delegation_context import (
            enter_non_dispatcher_owned_context,
            exit_non_dispatcher_owned_context,
        )

        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
        agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
        token = enter_non_dispatcher_owned_context()
        try:
            args = codex_mcp_context_args(agent)
        finally:
            exit_non_dispatcher_owned_context(token)
        assert not any("HERMES_KANBAN_TASK" in a for a in args)

    def test_forwards_delegated_child_marker(self, monkeypatch):
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args

        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", "1")
        agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
        args = codex_mcp_context_args(agent)
        assert (
            'mcp_servers.hermes-tools.env.HERMES_DELEGATED_CHILD_CONTEXT="1"' in args
        )

    def test_toml_escapes_special_values(self, monkeypatch):
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args

        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
        monkeypatch.setenv("HERMES_KANBAN_TASK", 't_"weird"\\path')
        agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
        args = codex_mcp_context_args(agent)
        # json.dumps escapes quotes/backslashes into a valid TOML basic string
        assert 'mcp_servers.hermes-tools.env.HERMES_KANBAN_TASK="t_\\"weird\\"\\\\path"' in args

    def test_empty_when_nothing_to_forward(self, monkeypatch):
        from types import SimpleNamespace

        from agent.codex_runtime import codex_mcp_context_args

        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
        agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
        assert codex_mcp_context_args(agent) == []


class TestRunCodexAppServerTurnWiresContext:
    """run_codex_app_server_turn passes the built `-c` overrides to the
    codex client factory via the session's client_factory injection seam."""

    def test_client_factory_receives_context_extra_args(self, monkeypatch):
        from types import SimpleNamespace

        import agent.codex_runtime as cr
        import agent.transports.codex_app_server_session as cas_session

        captured = {}

        class FakeSession:
            def __init__(self, **kwargs):
                captured["kwargs"] = kwargs

            def run_turn(self, **kwargs):
                raise RuntimeError("boom")

            def close(self):
                pass

        monkeypatch.setattr(
            cas_session, "CodexAppServerSession", FakeSession
        )
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)

        agent = SimpleNamespace(
            enabled_toolsets=["web", "kanban"],
            disabled_toolsets=None,
            session_cwd="/tmp/codex-test",
            event_callback=None,
            tool_progress_callback=None,
            tool_complete_callback=None,
            show_commentary=False,
        )
        result = cr.run_codex_app_server_turn(
            agent,
            user_message="hi",
            original_user_message="hi",
            messages=[],
            effective_task_id="t_test",
        )
        # The turn failed (FakeSession raises) but the wiring happened first.
        assert result.get("completed") is False

        factory = captured["kwargs"].get("client_factory")
        assert factory is not None
        assert factory.func.__name__ == "CodexAppServerClient"
        extra_args = factory.keywords.get("extra_args")
        assert (
            'mcp_servers.hermes-tools.env.HERMES_EFFECTIVE_TOOLSETS="web,kanban"'
            in extra_args
        )
