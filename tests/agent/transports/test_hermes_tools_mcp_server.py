"""Tests for the hermes-tools-as-MCP server module surface.

We don't run a live MCP session in unit tests — that requires the codex
subprocess + client + an event loop. These tests pin the static
contract: the module imports, the EXPOSED_TOOLS list is sane, and the
build helper assembles a server when the SDK is present.
"""

from __future__ import annotations

import inspect
from typing import get_args

from agent.transports.hermes_tools_mcp_server import (
    _signature_from_schema,
)


class TestSignatureFromSchema:
    """Test the JSON Schema -> Python signature conversion."""

    def test_simple_required_string_param(self):
        """A required string param becomes str with no default."""
        schema = {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        }
        sig, annots = _signature_from_schema(schema)

        assert len(sig.parameters) == 1
        param = sig.parameters["query"]
        assert param.name == "query"
        assert param.kind == inspect.Parameter.KEYWORD_ONLY
        assert annots["query"] == str
        assert param.default is inspect.Parameter.empty



    def test_skip_private_params(self):
        """Params starting with '_' are excluded from the signature."""
        schema = {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "_internal": {"type": "string"},
            },
            "required": ["query", "_internal"],
        }
        sig, annots = _signature_from_schema(schema)

        assert "_internal" not in sig.parameters
        assert "_internal" not in annots
        assert "query" in sig.parameters

    def test_all_json_types(self):
        """All JSON schema types map to correct Python types."""
        schema = {
            "type": "object",
            "properties": {
                "s": {"type": "string"},
                "i": {"type": "integer"},
                "n": {"type": "number"},
                "b": {"type": "boolean"},
                "a": {"type": "array"},
                "o": {"type": "object"},
            },
            "required": ["s", "i", "n", "b", "a", "o"],
        }
        sig, annots = _signature_from_schema(schema)

        assert annots["s"] == str
        assert annots["i"] == int
        assert annots["n"] == float
        assert annots["b"] == bool
        assert annots["a"] == list
        assert annots["o"] == dict








class TestModuleSurface:
    def test_module_imports_clean(self):
        from agent.transports import hermes_tools_mcp_server as m
        assert callable(m.main)
        assert callable(m._build_server)
        assert isinstance(m.EXPOSED_TOOLS, tuple)
        assert len(m.EXPOSED_TOOLS) > 0

    def test_exposed_tools_are_safe_subset(self):
        """We MUST NOT expose tools codex already has, because codex'
        own builtins are better-integrated with its sandbox + approvals.
        Specifically: no terminal/shell, no read_file/write_file, no
        patch — those are codex's built-in tools."""
        from agent.transports.hermes_tools_mcp_server import EXPOSED_TOOLS
        forbidden = {
            "terminal", "shell", "read_file", "write_file", "patch",
            "search_files", "process",
        }
        leaked = forbidden & set(EXPOSED_TOOLS)
        assert not leaked, (
            f"these tools must NOT be exposed via the codex callback "
            f"because codex has built-in equivalents: {leaked}"
        )






class TestMain:
    def test_main_returns_2_when_mcp_unavailable(self, monkeypatch):
        """When the mcp package isn't installed, main() should exit
        cleanly with code 2 and an install hint, not crash."""
        import agent.transports.hermes_tools_mcp_server as m

        def boom_build(*a, **kw):
            raise ImportError("mcp not installed")

        monkeypatch.setattr(m, "_build_server", boom_build)
        rc = m.main(["--verbose"])
        assert rc == 2

    def test_main_handles_keyboard_interrupt(self, monkeypatch):
        import agent.transports.hermes_tools_mcp_server as m

        class FakeServer:
            def run(self):
                raise KeyboardInterrupt()

        monkeypatch.setattr(m, "_build_server", lambda: FakeServer())
        rc = m.main([])
        assert rc == 0

    def test_main_returns_1_on_runtime_error(self, monkeypatch):
        import agent.transports.hermes_tools_mcp_server as m

        class CrashingServer:
            def run(self):
                raise RuntimeError("boom")

        monkeypatch.setattr(m, "_build_server", lambda: CrashingServer())
        rc = m.main([])
        assert rc == 1


# ---------------------------------------------------------------------------
# Effective toolset context propagation
#
# Codex builds the hermes-tools MCP subprocess env from the static
# config.toml env table, NOT from the parent process env, so the parent
# turn's per-platform toolset authorization is forwarded explicitly by
# the codex runtime (agent/codex_runtime.py::codex_mcp_context_args) via
# HERMES_EFFECTIVE_TOOLSETS / HERMES_DISABLED_TOOLSETS. The callback
# surface must be the intersection of EXPOSED_TOOLS with that parent
# authorization — kanban orchestrator tools must reappear for a parent
# that enabled kanban via platform_toolsets.cli, and must stay absent
# for parents that did not authorize them.
# ---------------------------------------------------------------------------

_CONFIG_CLI_KANBAN = (
    "model:\n  default: gpt-4o-mini\n"
    "platform_toolsets:\n"
    "  cli:\n    - hermes-cli\n    - kanban\n"
)

_CONFIG_TELEGRAM_KANBAN_ONLY = (
    "model:\n  default: gpt-4o-mini\n"
    "platform_toolsets:\n"
    "  webhook:\n    - hermes-webhook\n"
    "  telegram:\n    - hermes-telegram\n    - kanban\n"
)


def _build_mcp_surface(monkeypatch, tmp_path, config_yaml, extra_env=None):
    """Write an isolated HERMES_HOME config, set the callback env, build the
    real FastMCP server, and return the set of registered tool names."""
    from model_tools import _clear_tool_defs_cache
    from tools.registry import invalidate_check_fn_cache

    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(config_yaml)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_RUN_ID", raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)
    monkeypatch.delenv("HERMES_EFFECTIVE_TOOLSETS", raising=False)
    monkeypatch.delenv("HERMES_DISABLED_TOOLSETS", raising=False)
    for key, value in (extra_env or {}).items():
        monkeypatch.setenv(key, value)

    _clear_tool_defs_cache()
    invalidate_check_fn_cache()

    from agent.transports.hermes_tools_mcp_server import _build_server

    server = _build_server()
    try:
        tool_manager = server._tool_manager
        return {t.name for t in tool_manager.list_tools()}
    except Exception:
        return {t.name for t in server.list_tools()}


def _cli_effective_toolsets(monkeypatch, tmp_path, config_yaml, platform="cli"):
    """Resolve a platform's effective toolset list exactly like the CLI/gateway
    does (the value the runtime forwards as HERMES_EFFECTIVE_TOOLSETS)."""
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import _get_platform_tools

    home = tmp_path / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(config_yaml)
    monkeypatch.setenv("HERMES_HOME", str(home))
    cfg = load_config()
    return sorted(_get_platform_tools(cfg, platform))


class TestEffectiveToolsetContext:
    """The callback surface follows the parent turn's effective toolsets."""

    def test_cli_effective_toolsets_with_kanban_expose_kanban_list(
        self, monkeypatch, tmp_path
    ):
        """Parent CLI effective toolsets include Kanban (platform_toolsets.cli,
        no top-level toolsets) → the codex callback exposes kanban_list."""
        cli_toolsets = _cli_effective_toolsets(
            monkeypatch, tmp_path, _CONFIG_CLI_KANBAN
        )
        assert "kanban" in cli_toolsets  # RED precondition: platform resolution

        surface = _build_mcp_surface(
            monkeypatch,
            tmp_path,
            _CONFIG_CLI_KANBAN,
            extra_env={"HERMES_EFFECTIVE_TOOLSETS": ",".join(cli_toolsets)},
        )
        assert "kanban_list" in surface
        assert "kanban_create" in surface
        assert "kanban_unblock" in surface

    def test_effective_toolsets_without_kanban_keep_it_absent(
        self, monkeypatch, tmp_path
    ):
        """Parent effective toolsets exclude Kanban → kanban stays absent."""
        cli_toolsets = _cli_effective_toolsets(
            monkeypatch, tmp_path, _CONFIG_CLI_KANBAN
        )
        without_kanban = [t for t in cli_toolsets if t != "kanban"]

        surface = _build_mcp_surface(
            monkeypatch,
            tmp_path,
            _CONFIG_CLI_KANBAN,
            extra_env={"HERMES_EFFECTIVE_TOOLSETS": ",".join(without_kanban)},
        )
        assert not any(name.startswith("kanban_") for name in surface)

    def test_other_platform_kanban_does_not_leak_to_current_platform(
        self, monkeypatch, tmp_path
    ):
        """The same config may enable Kanban for another platform (telegram);
        the current platform (webhook — a narrow composite without kanban)
        excluding it must NOT gain it in the callback."""
        webhook_toolsets = _cli_effective_toolsets(
            monkeypatch, tmp_path, _CONFIG_TELEGRAM_KANBAN_ONLY, platform="webhook"
        )
        assert "kanban" not in webhook_toolsets  # RED precondition: excludes it

        surface = _build_mcp_surface(
            monkeypatch,
            tmp_path,
            _CONFIG_TELEGRAM_KANBAN_ONLY,
            extra_env={"HERMES_EFFECTIVE_TOOLSETS": ",".join(webhook_toolsets)},
        )
        assert not any(name.startswith("kanban_") for name in surface)

    def test_worker_gets_lifecycle_not_orchestrator_tools(
        self, monkeypatch, tmp_path
    ):
        """A task-scoped Kanban worker keeps its lifecycle surface (complete,
        block, heartbeat) but must NOT acquire orchestrator board-routing
        tools (kanban_list / kanban_unblock) even when its effective
        toolsets include kanban.

        NOTE: kanban_create / kanban_link are worker-accessible fan-out
        tools by design (their check_fn is _check_kanban_mode and their
        handlers only reject delegated children — see
        tools/kanban_tools.py::_handle_create docstring), so this test
        pins the actual orchestrator-only set: list/unblock."""
        cli_toolsets = _cli_effective_toolsets(
            monkeypatch, tmp_path, _CONFIG_CLI_KANBAN
        )
        surface = _build_mcp_surface(
            monkeypatch,
            tmp_path,
            _CONFIG_CLI_KANBAN,
            extra_env={
                "HERMES_EFFECTIVE_TOOLSETS": ",".join(cli_toolsets),
                "HERMES_KANBAN_TASK": "t_worker",
            },
        )
        assert "kanban_complete" in surface
        assert "kanban_block" in surface
        assert "kanban_heartbeat" in surface
        assert "kanban_show" in surface
        assert "kanban_list" not in surface
        assert "kanban_unblock" not in surface

    def test_delegated_child_cannot_gain_kanban(self, monkeypatch, tmp_path):
        """delegate_task lineage (HERMES_DELEGATED_CHILD_CONTEXT re-asserted
        by the runtime) denies ALL kanban tools even when the parent's
        effective toolsets include kanban."""
        cli_toolsets = _cli_effective_toolsets(
            monkeypatch, tmp_path, _CONFIG_CLI_KANBAN
        )
        surface = _build_mcp_surface(
            monkeypatch,
            tmp_path,
            _CONFIG_CLI_KANBAN,
            extra_env={
                "HERMES_EFFECTIVE_TOOLSETS": ",".join(cli_toolsets),
                "HERMES_DELEGATED_CHILD_CONTEXT": "1",
            },
        )
        assert not any(name.startswith("kanban_") for name in surface)

    def test_non_kanban_exposed_tools_unaffected(self, monkeypatch, tmp_path):
        """Existing non-Kanban hermes-tools keep working when the parent
        context is forwarded."""
        cli_toolsets = _cli_effective_toolsets(
            monkeypatch, tmp_path, _CONFIG_CLI_KANBAN
        )
        surface = _build_mcp_surface(
            monkeypatch,
            tmp_path,
            _CONFIG_CLI_KANBAN,
            extra_env={"HERMES_EFFECTIVE_TOOLSETS": ",".join(cli_toolsets)},
        )
        assert "skill_view" in surface
        assert "skills_list" in surface
        assert "text_to_speech" in surface

    def test_no_context_falls_back_to_default_and_kanban_stays_gated(
        self, monkeypatch, tmp_path
    ):
        """Without a forwarded context the callback keeps the historical
        default surface: kanban (platform-only config) stays absent —
        fail closed when the authorization context is missing."""
        surface = _build_mcp_surface(monkeypatch, tmp_path, _CONFIG_CLI_KANBAN)
        assert not any(name.startswith("kanban_") for name in surface)
        # non-kanban default surface still assembles
        assert "skill_view" in surface
