"""Tests for warn_deprecated_cwd_env_vars() migration warning."""


class TestDeprecatedCwdWarning:
    """Warn when MESSAGING_CWD or TERMINAL_CWD is set in .env."""

    def test_messaging_cwd_triggers_warning(self, monkeypatch, capsys):
        from hermes_cli import config as config_mod

        monkeypatch.setattr(
            config_mod,
            "load_env",
            lambda: {"MESSAGING_CWD": "/some/path"},
        )
        monkeypatch.delenv("TERMINAL_CWD", raising=False)

        config_mod.warn_deprecated_cwd_env_vars(config={})

        captured = capsys.readouterr()
        assert "MESSAGING_CWD" in captured.err
        assert "deprecated" in captured.err.lower()
        assert "config.yaml" in captured.err


    def test_both_deprecated_vars_warn(self, monkeypatch, capsys):
        from hermes_cli import config as config_mod

        monkeypatch.setattr(
            config_mod,
            "load_env",
            lambda: {
                "MESSAGING_CWD": "/msg/path",
                "TERMINAL_CWD": "/term/path",
            },
        )
        monkeypatch.setenv("TERMINAL_CWD", "/term/path")

        config_mod.warn_deprecated_cwd_env_vars(config={})

        captured = capsys.readouterr()
        assert "MESSAGING_CWD" in captured.err
        assert "TERMINAL_CWD" in captured.err

    def test_runtime_terminal_cwd_bridge_does_not_warn(self, monkeypatch, capsys):
        from hermes_cli import config as config_mod

        monkeypatch.setattr(config_mod, "load_env", lambda: {})
        monkeypatch.setenv("TERMINAL_CWD", "/home/ubuntu")
        monkeypatch.delenv("MESSAGING_CWD", raising=False)

        config_mod.warn_deprecated_cwd_env_vars(config={})

        captured = capsys.readouterr()
        assert captured.err == ""

    def test_kanban_worker_workspace_pin_does_not_warn(self, monkeypatch, capsys):
        workspace = "/worker/workspace"
        monkeypatch.delenv("MESSAGING_CWD", raising=False)
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_worker")
        monkeypatch.setenv("HERMES_KANBAN_WORKSPACE", workspace)
        monkeypatch.setenv("TERMINAL_CWD", workspace)
        monkeypatch.setattr(
            "hermes_cli.config.load_env",
            lambda: {"TERMINAL_CWD": workspace},
        )

        from hermes_cli.config import warn_deprecated_cwd_env_vars
        warn_deprecated_cwd_env_vars(config={})

        captured = capsys.readouterr()
        assert captured.err == ""
