"""Guards for scripts/docker-smoke.sh and scripts/docker_smoke.py.

The Docker smoke runs only by hand before a release, so nothing else notices
when it drifts from the acceptance client it borrows, or when the shell script
stops parsing. These checks need no Docker.
"""

from __future__ import annotations

import ast
import importlib
import pathlib
import shutil
import subprocess

import pytest

from acceptance.hc_client import HarborClerk, McpSession

ROOT = pathlib.Path(__file__).resolve().parents[1]
PY = ROOT / "scripts" / "docker_smoke.py"
SH = ROOT / "scripts" / "docker-smoke.sh"


def _attribute_calls(receiver: str) -> set[str]:
    """Names of every `<receiver>.<name>(...)` call in the smoke module."""
    tree = ast.parse(PY.read_text())
    names = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == receiver
        ):
            names.add(node.func.attr)
    return names


def test_module_imports_without_running():
    # Importing must not need the SMOKE_* environment or touch the network.
    mod = importlib.import_module("scripts.docker_smoke")
    assert callable(mod.main)
    assert mod.results == []


def test_every_client_method_the_smoke_calls_exists():
    used = _attribute_calls("hc")
    assert used, "found no hc.<method>() calls; the parser is not looking at the script"
    missing = sorted(n for n in used if not hasattr(HarborClerk, n))
    assert not missing, f"scripts/docker_smoke.py calls HarborClerk methods that no longer exist: {missing}"
    mcp_used = _attribute_calls("mcp") | {n for n in _attribute_calls("McpSession")}
    missing = sorted(n for n in mcp_used if not hasattr(McpSession, n))
    assert not missing, f"scripts/docker_smoke.py calls McpSession methods that no longer exist: {missing}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_shell_script_parses():
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_shell_script_never_binds_the_default_ports_or_reads_the_checkout_env():
    text = SH.read_text()
    # The gateway's 443 mapping is replaced, not added to: a merged list would
    # still bind 443 (taken by other software, or a real install).
    assert "ports: !override" in text
    # The stack reads a generated env file, never the operator's .env.
    assert '--env-file "$WORK/smoke.env"' in text
    for svc in ("app", "worker-io", "worker-cpu", "worker-llm", "watcher"):
        first_line = text.split(f"\n  {svc}:\n", 1)[1].splitlines()[0]
        assert first_line == "    env_file: !override", svc
    # Teardown is scoped to the smoke project.
    assert "docker compose -p hcsmoke" in text
