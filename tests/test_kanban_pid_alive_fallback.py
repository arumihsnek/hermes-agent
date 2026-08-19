"""Regression: _pid_alive must not crash when gateway.status is unavailable.

The MCP server's venv may lack gateway transitive deps (e.g. PyYAML).
``_pid_alive`` imported ``gateway.status._pid_exists`` which would raise
ImportError and prevent ``dispatch_once`` (→ ``detect_crashed_workers``)
from completing.  The fix wraps the import in a try/except and falls back
to POSIX ``os.kill(pid, 0)`` for liveness probing.
"""

from __future__ import annotations

import builtins
import os
import sys


def test_pid_alive_falls_back_when_gateway_import_blocked():
    """Simulate missing gateway deps: _pid_alive must not raise."""
    from hermes_cli.kanban_db import _pid_alive

    # Save and remove any cached gateway modules so the lazy import is
    # re-attempted and hits our blocker.
    saved = {}
    for key in list(sys.modules):
        if key == "gateway" or key.startswith("gateway."):
            saved[key] = sys.modules.pop(key)

    real_import = builtins.__import__

    def _block_gateway(name, *args, **kwargs):
        if name == "gateway" or name.startswith("gateway."):
            raise ImportError(f"simulated missing module: {name}")
        return real_import(name, *args, **kwargs)

    try:
        builtins.__import__ = _block_gateway
        # Current process PID should be alive.
        assert _pid_alive(os.getpid()) is True
        # An absurdly high PID should not be alive.
        assert _pid_alive(2**30) is False
    finally:
        builtins.__import__ = real_import
        # Restore cached gateway modules.
        sys.modules.update(saved)


def test_pid_alive_with_gateway_import_intact():
    """Normal path: when gateway.status is importable, _pid_alive works."""
    from hermes_cli.kanban_db import _pid_alive

    # Current process is alive.
    assert _pid_alive(os.getpid()) is True
    # Invalid PIDs return False.
    assert _pid_alive(0) is False
    assert _pid_alive(-1) is False
    assert _pid_alive(None) is False
    # Very high PID is not alive.
    assert _pid_alive(2**30) is False
