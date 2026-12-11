"""Guards for scripts/docker-smoke.sh and scripts/docker_smoke.py.

The Docker smoke runs only by hand before a release, so nothing else notices
when it drifts from the acceptance client it borrows, from the API's request
models, or from docker-compose.yml, or when the shell script stops parsing.
These checks need no Docker.
"""

from __future__ import annotations

import ast
import base64
import dataclasses
import fnmatch
import inspect
import io
import itertools
import json
import os
import pathlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import time
import types
from contextlib import redirect_stdout
from typing import Any

import httpx
import pytest
import yaml

from acceptance.hc_client import HarborClerk, McpSession
from harbor_clerk.api.scope import FULL_TIER_TOOLS, SEARCH_TIER_TOOLS
from harbor_clerk.llm.models import get_model
from harbor_clerk.password_validation import validate_password
from scripts import docker_smoke as smoke

ROOT = pathlib.Path(__file__).resolve().parents[1]
PY = ROOT / "scripts" / "docker_smoke.py"
SH = ROOT / "scripts" / "docker-smoke.sh"
COMPOSE = ROOT / "docker-compose.yml"


@pytest.fixture(autouse=True)
def _fresh_results(monkeypatch):
    monkeypatch.setattr(smoke, "results", [])
    monkeypatch.setattr(smoke, "ID2NAME", {})


# ── the Python side: calls into the acceptance client ────────────────────────


def _receiver_is(node: ast.AST, name: str) -> bool:
    """`name` or `<anything>.name`: catches `hc.x()` and `run.hc.x()` alike."""
    return (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.Attribute) and node.attr == name)


def _calls(receiver: str) -> list[ast.Call]:
    tree = ast.parse(PY.read_text())
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and _receiver_is(node.func.value, receiver)
    ]


def test_every_client_method_the_smoke_calls_exists():
    used = {c.func.attr for c in _calls("hc")}
    assert len(used) > 10, f"found only {used}; the parser is not looking at the script"
    missing = sorted(n for n in used if not hasattr(HarborClerk, n))
    assert not missing, f"scripts/docker_smoke.py calls HarborClerk methods that no longer exist: {missing}"
    mcp_used = {c.func.attr for c in _calls("mcp")} | {c.func.attr for c in _calls("McpSession")}
    assert mcp_used, "found no McpSession calls"
    missing = sorted(n for n in mcp_used if not hasattr(McpSession, n))
    assert not missing, f"scripts/docker_smoke.py calls McpSession methods that no longer exist: {missing}"


def test_the_smoke_uses_no_private_client_attribute():
    # A private attribute (hc._http) is outside the method guard above: renaming it breaks the smoke silently.
    tree = ast.parse(PY.read_text())
    private = sorted(
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr.startswith("_")
        and any(_receiver_is(node.value, r) for r in ("hc", "mcp", "McpSession", "HarborClerk"))
    )
    assert not private, f"scripts/docker_smoke.py reaches into the client's private attributes: {private}"


def _body_fields() -> dict[str, set[str]]:
    """Where each `**body`/`**params` client method sends its extra keywords, and the names that accepts.
    Pydantic drops an unknown key silently (a `limit=` on search did nothing), so they are checked here."""
    from harbor_clerk.api.routes.documents import list_documents
    from harbor_clerk.api.schemas.api_keys import CreateApiKeyRequest
    from harbor_clerk.api.schemas.research import StartResearchRequest
    from harbor_clerk.api.schemas.search import FindAllRequest, SearchRequest

    return {
        "search": set(SearchRequest.model_fields),
        "find_all": set(FindAllRequest.model_fields),
        "create_api_key": set(CreateApiKeyRequest.model_fields),
        "stream_research": set(StartResearchRequest.model_fields),
        "list_documents": set(inspect.signature(list_documents).parameters),
        "request": set(inspect.signature(httpx.Client.request).parameters),
    }


def test_every_keyword_the_smoke_passes_is_accepted():
    fields = _body_fields()
    checked = 0
    for cls, receivers in ((HarborClerk, ("hc",)), (McpSession, ("mcp", "McpSession"))):
        for receiver in receivers:
            for call in _calls(receiver):
                name = call.func.attr
                params = inspect.signature(getattr(cls, name)).parameters
                named = {p for p, v in params.items() if v.kind is not inspect.Parameter.VAR_KEYWORD}
                takes_any = any(v.kind is inspect.Parameter.VAR_KEYWORD for v in params.values())
                for kw in call.keywords:
                    if kw.arg is None or kw.arg in named:
                        continue
                    assert takes_any, f"line {call.lineno}: {cls.__name__}.{name}() takes no {kw.arg}="
                    assert name in fields, f"line {call.lineno}: map {cls.__name__}.{name}'s **kwargs in _body_fields"
                    assert kw.arg in fields[name], f"line {call.lineno}: {name}({kw.arg}=...) is not an accepted field"
                    checked += 1
    assert checked >= 5, "checked almost no keywords; the walk is not seeing the calls"


def _request_paths() -> list[tuple[int, str, str]]:
    """(line, method, path template) of every `hc.request(METHOD, path)` with a literal path;
    an f-string's fields become `{}`."""
    found = []
    for call in _calls("hc"):
        if call.func.attr != "request":
            continue
        method, path = call.args[:2]
        assert isinstance(method, ast.Constant), f"line {call.lineno}: give hc.request a literal method"
        if isinstance(path, ast.Constant):
            template = path.value
        elif isinstance(path, ast.JoinedStr):
            template = "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in path.values)
        else:
            raise AssertionError(f"line {call.lineno}: give hc.request a literal or f-string path")
        found.append((call.lineno, method.value, template))
    return found


def test_every_raw_request_path_is_a_route():
    # The app's own OpenAPI paths, as gen_docs reads them: full paths, with {param} templates.
    from harbor_clerk.api.app import create_app

    def pattern(path: str) -> re.Pattern:
        return re.compile("^" + re.sub(r"\\\{[^/]*?\\\}", "[^/]+", re.escape(path)) + "$")

    routes = [(pattern(path), {m.upper() for m in ops}) for path, ops in create_app().openapi()["paths"].items()]
    assert any(rx.match("/api/docs/x/download") for rx, _ in routes), "path templates are not being matched"
    used = _request_paths()
    assert len(used) >= 6, used
    for line, method, template in used:
        sample = template.replace("{}", "x")
        assert any(rx.match(sample) and method in methods for rx, methods in routes), (
            f"line {line}: {method} {template} matches no route of the app"
        )


def test_client_constructor_keywords_exist():
    tree = ast.parse(PY.read_text())
    ctor = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "HarborClerk"]
    assert ctor, "found no HarborClerk(...) call"
    params = set(inspect.signature(HarborClerk.__init__).parameters)
    for call in ctor:
        assert {kw.arg for kw in call.keywords} <= params, call.lineno


# ── the shell side ───────────────────────────────────────────────────────────


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_shell_script_parses():
    proc = subprocess.run(["bash", "-n", str(SH)], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


class _Override(list):
    """A YAML `!override` sequence."""


class _OverrideLoader(yaml.SafeLoader):
    pass


_OverrideLoader.add_constructor("!override", lambda loader, node: _Override(loader.construct_sequence(node)))


def _override() -> dict[str, Any]:
    """The override file the script writes, with its shell variables left as text."""
    text = SH.read_text()
    m = re.search(r'cat >"\$WORK/override\.yml" <<YAML\n(.*?)\nYAML\n', text, re.S)
    assert m, "the override heredoc moved; update this test"
    return yaml.load(m.group(1), Loader=_OverrideLoader)["services"]


def test_override_isolates_every_service_that_reads_the_env_file_or_the_watch_folder():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    override = _override()
    with_env = {n for n, s in services.items() if "env_file" in s}
    with_watch = {
        n for n, s in services.items() if any(str(v).startswith("./data/watch:") for v in s.get("volumes", []))
    }
    assert {"app", "watcher"} <= with_env and {"app", "watcher"} <= with_watch, "compose parsing found too little"
    for name in with_env:
        env_file = (override.get(name) or {}).get("env_file")
        # Replaced, not merged: a merged list would still read the operator's .env.
        assert isinstance(env_file, _Override) and env_file == ["$WORK/smoke.env"], name
    for name in with_watch:
        # Compose merges volumes by container path, so this replaces the checkout's ./data/watch mount.
        assert "$WATCH:/data/watch:ro" in (override.get(name) or {}).get("volumes", []), name
    # The gateway's 443 mapping is replaced, not added to: a merged list would still bind 443.
    ports = override["gateway"]["ports"]
    # Loopback only: between `up` and the smoke's setup, anyone who reached the port could become admin.
    assert isinstance(ports, _Override) and ports == ["127.0.0.1:$PORT:443"]
    # Health echoes app's BUILD_HASH: the script's proof that the API on the port is this run's.
    assert override["app"]["environment"]["BUILD_HASH"] == "$BUILD_TAG"
    assert "./data/watch" not in SH.read_text()


def test_shell_script_is_scoped_to_its_own_project():
    text = SH.read_text()
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    compose_lines = [ln for ln in code if "docker compose" in ln and not ln.lstrip().startswith("echo ")]
    # Every Compose call goes through DC, which names this run's project. Its first value, set
    # before the traps, is a placeholder cleanup never runs (no smoke.env exists yet).
    assert compose_lines[0] == "DC=(docker compose)", compose_lines
    assert len(compose_lines) == 2 and compose_lines[1].startswith('DC=(docker compose -p "$PROJECT" '), compose_lines
    assert re.search(r'^PROJECT="hcsmoke-\$\(od -An -N4 -tx1 /dev/urandom', text, re.M), (
        "the project name is not unique"
    )
    # Teardown, like every other Compose call, goes through DC; there is no `down` before `up`.
    downs = [ln for ln in code if re.search(r"\bdown -v\b", ln)]
    assert len(downs) == 2 and all('"${DC[@]}"' in ln for ln in downs), downs
    assert text.index("down -v") > text.index("cleanup() {") and text.index("trap cleanup EXIT") > text.index("down -v")
    # Fails rather than carrying on: errexit, a checked `up`, a port check before it, bounded curls.
    assert "set -euo pipefail" in text
    assert re.search(r'^if ! run_child "\$\{DC\[@\]\}" up -d ', text, re.M)
    # Every long command runs under run_child, so a signal is acted on at once.
    for long_cmd in (
        r"^run_child uv sync ",
        r'^  if ! run_child "\$\{DC\[@\]\}" build ',
        r"^  run_child sleep 10$",
        r"^run_child env SMOKE_BASE=",
    ):
        assert re.search(long_cmd, text, re.M), long_cmd
    # Once before the slow parts, and again after the build, right before `up`.
    assert text.index("port_free ||") < text.index("uv sync")
    assert text.index("for svc in") < text.rindex("port_free ||") < text.index("up -d")
    curls = [ln for ln in code if re.search(r"\bcurl\b", ln)]
    assert curls and all("--max-time" in ln for ln in curls), curls
    # The checkout's .venv is never synced: uv runs in a private environment.
    assert text.index('export UV_PROJECT_ENVIRONMENT="$WORK/venv"') < text.index("uv sync")


def _bash(script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-c", script, "bash", *args], capture_output=True, text=True, timeout=30, env=env)


def _shell_function(name: str) -> str:
    m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", SH.read_text(), re.S | re.M)
    assert m, f"{name}() moved; update this test"
    return m.group(0)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_shell_script_unsets_what_compose_interpolates(tmp_path):
    text = SH.read_text()
    m = re.search(r"^for v in \$\((grep .*?)\) \\$", text, re.M)
    assert m, "the unset loop moved; update this test"
    names_of = m.group(1).replace('"$(dirname "$0")/../docker-compose.yml"', '"$1"')
    # The loop's own pipeline, run on the real compose file and on one using bare $VAR too.
    sample = tmp_path / "compose.yml"
    sample.write_text(COMPOSE.read_text() + "\nx:\n  a: $BARE_VAR\n  b: ${BRACED:-d}\n")
    for path in (COMPOSE, sample):
        found = set(_bash(names_of, str(path)).stdout.split())
        expected = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", path.read_text()))
        assert found == expected and "HARBOR_CLERK_MASTER_KEY" in found, path
    assert {"BARE_VAR", "BRACED"} <= set(_bash(names_of, str(sample)).stdout.split())
    assert 'unset "$v"' in text
    # Before the script's own values are set, and no compose variable is one of the script's.
    assert text.index('unset "$v"') < text.index("ROOT=$(")
    own = set(re.findall(r"(?<![\w-])([A-Za-z_][A-Za-z0-9_]*)=", text))
    assert {"WORK", "STAGE", "PORT", "MODEL", "CHILD"} <= own, own
    assert not (set(_bash(names_of, str(COMPOSE)).stdout.split()) & own), own


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
@pytest.mark.parametrize(("curl_rc", "free"), [(7, True), (0, False), (28, False), (35, False), (52, False)])
def test_port_free_only_when_nothing_accepts_the_connection(tmp_path, curl_rc, free):
    # A stub curl: no network. 7 is "failed to connect"; anything else means something answered or hung.
    (tmp_path / "curl").write_text(f"#!/bin/sh\nexit {curl_rc}\n")
    (tmp_path / "curl").chmod(0o755)
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "PORT": "1"}
    proc = _bash(_shell_function("port_free") + "port_free", env=env)
    assert (proc.returncode == 0) is free, proc


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_final_summary_names_the_stage_that_failed(tmp_path):
    fn = _shell_function("final_summary")
    env = {"PATH": "/usr/bin:/bin", "WORK": str(tmp_path), "STAGE": "build"}
    line = _bash(fn + "final_summary 1", env=env).stdout.strip()
    assert line.startswith("SUMMARY ")
    data = json.loads(line[len("SUMMARY ") :])
    assert data["stage"] == "build" and data["exit"] == 1 and data["failed"] == 1 and data["passed"] == 0
    assert data["results"] == [
        {"area": "build", "check": "stage completed", "ok": False, "note": data["results"][0]["note"]}
    ]
    # Once the checks ran, their summary is the line.
    (tmp_path / "summary.json").write_text('{"passed": 3, "failed": 0, "exit": 0, "results": []}')
    assert (
        _bash(fn + "final_summary 0", env=env).stdout
        == 'SUMMARY {"passed": 3, "failed": 0, "exit": 0, "results": []}\n'
    )


def _cleanup_env(tmp_path: pathlib.Path, **extra: str) -> tuple[dict, pathlib.Path, pathlib.Path]:
    work, run_dir = tmp_path / "work", tmp_path / "run"
    for d in (work, run_dir / "watch" / "smoke", run_dir / "staging", run_dir / "logs"):
        d.mkdir(parents=True)
    (run_dir / "logs" / "build.log").write_text("built")
    (work / "admin").write_text("secret")
    env = {
        "PATH": "/usr/bin:/bin",
        "WORK": str(work),
        "RUN_DIR": str(run_dir),
        "WATCH": str(run_dir / "watch"),
        "STAGING": str(run_dir / "staging"),
        "LOGS": str(run_dir / "logs"),
        "STAGE": "run",
        "PROJECT": "hcsmoke-test",
        "BASE": "https://localhost:1",
        **extra,
    }
    return env, work, run_dir


def _cleanup_script(rc: int, dc: str = "DC=(docker)") -> str:
    return _shell_function("final_summary") + _shell_function("cleanup") + f"{dc}; (exit {rc}); cleanup"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
@pytest.mark.parametrize("rc", [0, 1])
def test_cleanup_keeps_the_logs_only_when_the_run_failed(tmp_path, rc):
    env, work, run_dir = _cleanup_env(tmp_path)
    if rc == 0:
        (work / "summary.json").write_text('{"passed": 1, "failed": 0, "exit": 0, "results": []}')
    # No smoke.env in WORK, so cleanup has no project to take down and calls no docker.
    proc = _bash(_cleanup_script(rc), env=env)
    assert proc.returncode == rc, proc
    assert proc.stdout.splitlines()[-1].startswith("SUMMARY ")
    assert not work.exists(), "the credentials outlive the run"
    if rc == 0:
        assert not run_dir.exists()
    else:
        assert (run_dir / "logs" / "build.log").exists() and f"logs kept: {run_dir / 'logs'}" in proc.stdout
        assert not (run_dir / "watch").exists() and not (run_dir / "staging").exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
@pytest.mark.parametrize("rc", [0, 1])
def test_smoke_keep_keeps_everything_the_printed_teardown_names(tmp_path, rc):
    env, work, run_dir = _cleanup_env(tmp_path, SMOKE_KEEP="1")
    for name in ("smoke.env", "override.yml"):
        (work / name).write_text("x")
    if rc == 0:
        (work / "summary.json").write_text('{"passed": 1, "failed": 0, "exit": 0, "results": []}')
    dc = 'DC=(docker compose -p "$PROJECT" --env-file "$WORK/smoke.env" -f /dev/null -f "$WORK/override.yml")'
    # A stub docker: the KEEP branch must not call it.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "docker").write_text("#!/bin/sh\necho DOCKER-CALLED\n")
    (tmp_path / "bin" / "docker").chmod(0o755)
    env["PATH"] = f"{tmp_path / 'bin'}:/usr/bin:/bin"
    proc = _bash(_cleanup_script(rc, dc), env=env)
    assert proc.returncode == rc, proc
    assert "DOCKER-CALLED" not in proc.stdout
    assert proc.stdout.splitlines()[-1].startswith("SUMMARY ")
    assert (work / "admin").read_text() == "secret" and (run_dir / "watch" / "smoke").is_dir()
    teardown = next(ln for ln in proc.stdout.splitlines() if " down -v " in ln).strip()
    words = shlex.split(teardown.split(" && ")[0])
    named = [words[i + 1] for i, w in enumerate(words) if w in ("--env-file", "-f")]
    assert named == [str(work / "smoke.env"), "/dev/null", str(work / "override.yml")]
    assert all(pathlib.Path(n).exists() for n in named), named
    assert shlex.split(teardown.split(" && ")[1]) == ["rm", "-rf", str(work), str(run_dir)]


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_a_failure_before_anything_was_set_still_ends_in_a_summary(tmp_path):
    # As right after the traps are installed: the script's values are all still empty.
    env = {"PATH": "/usr/bin:/bin", "STAGE": "setup"}
    script = _shell_function("final_summary") + _shell_function("cleanup")
    script += (
        "ROOT= WORK= RUN_DIR= WATCH= STAGING= LOGS= PROJECT= BASE= CHILD=; DC=(docker compose); (exit 128); cleanup"
    )
    proc = _bash(script, env=env)
    assert proc.returncode == 128, proc
    data = json.loads(proc.stdout.splitlines()[-1][len("SUMMARY ") :])
    assert data["stage"] == "setup" and data["exit"] == 128


def _signal_harness(tmp_path: pathlib.Path) -> str:
    """The script's run_child, on_signal and trap lines, a cleanup that reports, and a long
    child that says when SIGTERM reaches it."""
    traps = "\n".join(ln for ln in SH.read_text().splitlines() if re.match(r"^trap '?on_signal", ln))
    assert traps.count("on_signal") == 2, traps
    child = tmp_path / "child.sh"
    # Its own sleep writes nowhere and dies with it, so only the harness holds the output pipe.
    child.write_text("trap 'echo child-got-TERM; kill $s; exit 0' TERM\nsleep 30 >/dev/null 2>&1 &\ns=$!\nwait\n")
    return (
        "CHILD=\n"
        + _shell_function("run_child")
        + _shell_function("on_signal")
        + 'cleanup() { local rc=$?; echo "cleanup rc=$rc"; exit "$rc"; }\n'
        + "trap cleanup EXIT\n"
        + traps
        + f"\nrun_child sh {child}\necho not-reached\n"
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
@pytest.mark.parametrize(("sig", "code"), [("TERM", 143), ("INT", 130)])
def test_a_signal_reaches_the_long_child_and_cleanup_runs_at_once(tmp_path, sig, code):
    import signal

    proc = subprocess.Popen(
        ["bash", "-c", _signal_harness(tmp_path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    time.sleep(1)
    t0 = time.monotonic()
    proc.send_signal(getattr(signal, f"SIG{sig}"))
    try:
        out, _ = proc.communicate(timeout=15)
    finally:
        proc.kill()
    assert time.monotonic() - t0 < 10, "the signal waited for the child"
    assert proc.returncode == code, out
    assert "child-got-TERM" in out and f"cleanup rc={code}" in out and "not-reached" not in out, out


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not installed")
def test_final_summary_reports_the_scripts_own_exit(tmp_path):
    # An INT the script passed on as TERM: the Python wrote 143, the script exits 130.
    (tmp_path / "summary.json").write_text(
        '{"passed": 2, "failed": 1, "exit": 143, "results": [{"note": "\\"exit\\": 7"}]}'
    )
    env = {"PATH": "/usr/bin:/bin", "WORK": str(tmp_path), "STAGE": "run"}
    line = _bash(_shell_function("final_summary") + "final_summary 130", env=env).stdout.strip()
    data = json.loads(line[len("SUMMARY ") :])
    assert data["exit"] == 130 and data["results"] == [{"note": '"exit": 7'}], data


def test_the_traps_come_before_anything_that_can_fail():
    text = "\n".join(ln for ln in SH.read_text().splitlines() if not ln.lstrip().startswith("#"))
    trap_at = text.index("trap cleanup EXIT")
    for first_use in ("$(git ", "mktemp", "od -An", "grep -oE", 'cd "$ROOT"'):
        assert trap_at < text.index(first_use), first_use
    # Every value cleanup and final_summary read is set before the traps.
    assert text.index("ROOT= WORK= RUN_DIR= WATCH= STAGING= LOGS= PROJECT= BASE= CHILD=") < trap_at
    assert text.index("DC=(docker compose)") < trap_at


def test_the_summary_is_the_last_thing_the_script_prints():
    body = _shell_function("cleanup")
    tail = body[body.index('final_summary "$rc"') :].splitlines()[1:]
    assert all(not ln.strip().startswith(("echo", "printf")) for ln in tail), tail
    # Every exit goes through cleanup, and the Python writes its summary to the file final_summary prints.
    text = SH.read_text()
    assert "trap cleanup EXIT" in text and 'SMOKE_SUMMARY_FILE="$WORK/summary.json"' in text


def test_the_build_loop_builds_every_service_compose_builds():
    services = yaml.safe_load(COMPOSE.read_text())["services"]
    built = {name for name, s in services.items() if "build" in s}
    m = re.search(r"^for svc in ([\w -]+); do$", SH.read_text(), re.M)
    assert m, "the build loop moved; update this test"
    # One at a time: a service left out would be built by `up`, in parallel with the rest.
    assert set(m.group(1).split()) == built


def _dockerfile_sources() -> list[str]:
    """Every COPY source and bind-mount source in docker/*.Dockerfile, but not --from copies."""
    sources = []
    for f in sorted((ROOT / "docker").glob("*.Dockerfile")):
        for line in f.read_text().splitlines():
            line = line.strip()
            if line.startswith("COPY ") and "--from=" not in line:
                sources += [s for s in line.split()[1:-1] if not s.startswith("--")]
            sources += re.findall(r"type=bind,source=([^,\s]+)", line)
    assert sources, "found no COPY sources"
    return sources


def test_dockerignore_drops_nothing_a_dockerfile_copies():
    entries = [
        ln.strip().rstrip("/")
        for ln in (ROOT / ".dockerignore").read_text().splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert {"**/.venv", "**/node_modules", ".worktrees", ".claude/worktrees", ".git", ".env", "data"} <= set(entries)
    for source in _dockerfile_sources():
        source = source.rstrip("/").removesuffix("*")
        if source in (".", ""):
            continue  # the whole context: the ignore list exists to trim it
        parts = pathlib.PurePosixPath(source).parts
        ancestors = ["/".join(parts[: i + 1]) for i in range(len(parts))]
        for entry in entries:
            bare = entry.removeprefix("**/")
            hit = any(
                fnmatch.fnmatch(a, entry)
                or (entry.startswith("**/") and fnmatch.fnmatch(pathlib.PurePosixPath(a).name, bare))
                for a in ancestors
            )
            assert not hit, f".dockerignore {entry!r} drops {source!r}, which a Dockerfile copies"


def test_default_model_is_curated_and_matches_compose():
    default = re.search(r"MODEL=\$\{SMOKE_MODEL:-([\w.-]+)\}", SH.read_text()).group(1)
    model = get_model(default)
    assert model is not None, default
    assert f"${{LLM_MODEL_FILE-{model.filename}}}" in COMPOSE.read_text()


# ── prepare: password, env file, admin file ──────────────────────────────────


def test_generated_password_always_passes_the_server_policy(monkeypatch):
    email = smoke.make_admin_email()
    for _ in range(2000):
        pw = smoke.make_admin_password()
        assert validate_password(pw, email) == [], pw
    # Whatever the random part lacks, the suffix supplies.
    for token in ("_" * 24, "a" * 24, "A" * 24, "1" * 24):
        monkeypatch.setattr(smoke.secrets, "token_urlsafe", lambda n, t=token: t)
        assert validate_password(smoke.make_admin_password(), email) == [], token


def test_render_env_sets_fresh_secrets_and_the_model_file():
    example = (ROOT / ".env.example").read_text()
    env = smoke.render_env(example, model_file="X.gguf")
    lines = dict(ln.split("=", 1) for ln in env.splitlines() if "=" in ln and not ln.startswith("#"))
    assert lines["SECRET_KEY"] not in ("", "change-me-in-production")
    assert len(base64.b64decode(lines["HARBOR_CLERK_MASTER_KEY"])) == 32
    assert [ln for ln in env.splitlines() if "LLM_MODEL_FILE" in ln] == ["LLM_MODEL_FILE=X.gguf"]
    with pytest.raises(SystemExit):
        smoke.render_env("SECRET_KEY=x\n", model_file="X.gguf")  # no master key line


def test_prepare_writes_private_files(tmp_path):
    smoke.prepare(str(ROOT / ".env.example"), str(tmp_path), "qwen35-4b")
    for name in ("smoke.env", "admin"):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600, name
    assert f"LLM_MODEL_FILE={get_model('qwen35-4b').filename}" in (tmp_path / "smoke.env").read_text()
    email, password = (tmp_path / "admin").read_text().splitlines()
    assert validate_password(password, email) == []
    with pytest.raises(SystemExit, match="unknown SMOKE_MODEL"):
        smoke.prepare(str(ROOT / ".env.example"), str(tmp_path), "no-such-model")


# ── run: every area reports, and the summary always prints ───────────────────


def _run(hc: Any = None) -> smoke.Run:
    return smoke.Run(
        hc=hc, base="https://x", build="b", creds=["a@x", "p"], watch=pathlib.Path("/nonexistent"), model="m", gt={}
    )


def _main(areas) -> tuple[int, str, dict]:
    out = io.StringIO()
    with redirect_stdout(out):
        code = smoke.main(_run(), areas, final=[])
    text = out.getvalue()
    line = next(ln for ln in text.splitlines() if ln.startswith("SUMMARY "))
    return code, text, json.loads(line[len("SUMMARY ") :])


def _boom(run):
    raise RuntimeError("kaput")


def _ok(name):
    return lambda run: smoke.check(name, "fine", True)


def test_an_area_that_raises_is_a_fail_and_the_next_area_still_runs():
    code, text, summary = _main([("a", _boom, False), ("b", _ok("b"), False)])
    assert code == 1
    assert "FAIL [a] area ran to completion — RuntimeError: kaput" in text
    assert summary["passed"] == 1 and summary["failed"] == 1


def test_a_fatal_area_stops_the_run_with_a_summary():
    code, _, summary = _main([("startup", _boom, True), ("b", _ok("b"), False)])
    assert code == 1 and summary["passed"] == 0 and summary["failed"] == 1


def test_refusal_stops_everything_and_exits_2():
    def refuse(run):
        raise smoke.Refused("not ours")

    code, text, summary = _main([("startup", refuse, False), ("b", _ok("b"), False)])
    assert code == 2 and summary["passed"] == 0 and "refusing: not ours" in text


def test_summary_prints_even_on_an_unexpected_error(monkeypatch):
    monkeypatch.setattr(smoke, "run_areas", lambda run, areas: (_ for _ in ()).throw(SystemExit(9)))
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(SystemExit):
        smoke.main(_run(), [])
    assert "SUMMARY " in out.getvalue()


@pytest.mark.parametrize(("exc", "code"), [(KeyboardInterrupt(), 130), (smoke.Interrupted(143), 143)])
def test_an_interrupt_is_a_failure_with_the_signal_exit_code(monkeypatch, exc, code):
    def interrupted(run, areas):
        smoke.check("a", "fine", True)
        raise exc

    monkeypatch.setattr(smoke, "run_areas", interrupted)
    out = io.StringIO()
    with redirect_stdout(out):
        got = smoke.main(_run(), [])
    data = json.loads(out.getvalue().split("SUMMARY ", 1)[1])
    assert got == code and data["exit"] == code and data["failed"] == 1, data


def test_a_run_installs_the_signal_handlers_before_its_checks(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(smoke, "install_signal_handlers", lambda: order.append("handlers"))
    monkeypatch.setattr(smoke, "main", lambda run, summary_file=None: order.append("main") or 0)
    (tmp_path / "admin").write_text("admin@x\npw\n")
    for name, value in {
        "SMOKE_BASE": "https://localhost:1",
        "SMOKE_BUILD": "b",
        "SMOKE_CREDS": str(tmp_path / "admin"),
        "SMOKE_WATCH": str(tmp_path),
        "SMOKE_MODEL": "m",
        "SMOKE_STAGING": str(tmp_path),
        "SMOKE_COMPOSE": "docker\ncompose",
    }.items():
        monkeypatch.setenv(name, value)
    assert smoke.run_from_env() == 0 and order == ["handlers", "main"]


def test_signal_handlers_raise_once_then_ignore_the_rest():
    import signal

    saved = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)
    try:
        smoke.install_signal_handlers()
        with pytest.raises(smoke.Interrupted) as caught:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(1)  # the handler runs between bytecodes; this bounds the wait
        assert caught.value.code == 143
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, saved[0])
        signal.signal(signal.SIGTERM, saved[1])


def test_all_pass_exits_0_and_no_checks_is_a_failure():
    assert _main([("a", _ok("a"), False)])[0] == 0
    smoke.results.clear()
    assert _main([])[0] == 1


class _FakeHC:
    def __init__(self, health_build="b", needs_setup=True):
        self.health_build, self.needs_setup, self.calls = health_build, needs_setup, []

    def health(self):
        return {"status": "healthy", "build": self.health_build}

    def setup_status(self):
        return {"needs_setup": self.needs_setup}

    def request(self, method, path, **kw):
        self.calls.append((method, path))
        return httpx.Response(201 if path == "/api/setup" else 202)


class _TokenHC(_FakeHC):
    """A fresh stack whose setup answers with tokens, as the real /api/setup does."""

    TOKEN = "eyJsmoke-token-must-not-be-printed"

    def request(self, method, path, **kw):
        self.calls.append((method, path))
        if path == "/api/setup":
            return httpx.Response(201, json={"access_token": self.TOKEN, "refresh_token": self.TOKEN})
        return httpx.Response(202)

    def login(self, email, password):
        return {"access_token": self.TOKEN}

    def me(self):
        return {"role": "admin"}


def test_startup_never_prints_the_setup_tokens():
    hc = _TokenHC()
    out = io.StringIO()
    with redirect_stdout(out):
        smoke.area_startup(_run(hc))
    text = out.getvalue() + json.dumps(smoke.results)
    assert "PASS [startup] admin setup" in out.getvalue()
    assert _TokenHC.TOKEN not in text


@pytest.mark.parametrize("hc", [_FakeHC(health_build="dev"), _FakeHC(needs_setup=False)])
def test_startup_refuses_another_instance_before_touching_it(hc):
    with pytest.raises(smoke.Refused):
        smoke.area_startup(_run(hc))
    assert hc.calls == []


def test_ocr_counts_only_a_real_run():
    skipped = {"needs_ocr": True, "jobs": [{"stage": "ocr", "status": "done", "progress_total": None}]}
    ran = {"needs_ocr": True, "jobs": [{"stage": "ocr", "status": "done", "progress_total": 2}]}
    assert not smoke.ocr_ran(skipped)
    assert smoke.ocr_ran(ran)
    assert not smoke.ocr_ran({**ran, "needs_ocr": False})


class _SearchHC:
    def __init__(self):
        self.searches = []

    def search(self, query, **body):
        self.searches.append((query, body))
        return {"hits": [{"doc_id": "scan", "citation": "c"}]}

    def find_all(self, query, **body):
        return {"results": []}


def test_ocr_phrase_check_requires_the_literal_phrase():
    hc = _SearchHC()
    run = _run(hc)
    run.gt = {
        "queries": {
            "known_answer": {"query": "q", "exact_phrase": "one further term"},
            "french": {"query": "f", "expected_top": "x"},
            "find_all": {"phrase": "p", "expected_docs": []},
        }
    }
    run.by_name = {"lease-agreement-scan.pdf": {"doc_id": "scan"}}
    smoke.area_search(run)
    scoped = [b for _, b in hc.searches if b.get("doc_ids") == ["scan"]]
    assert scoped == [{"doc_ids": ["scan"], "text_contains": "one further term"}]


class _FakeMcp:
    def __init__(self, tools):
        self.tools = tools

    def list_tool_names(self):
        return sorted(self.tools)

    def call_tool(self, name, args):
        return None


class _KeyHC:
    def __init__(self):
        self.deleted = []

    def create_api_key(self, name, **kw):
        return {"raw_key": "k", "key_id": "id1"}

    def delete_api_key(self, key_id):
        self.deleted.append(key_id)


def test_mcp_tier_check_fails_when_a_higher_tier_tool_leaks(monkeypatch):
    monkeypatch.setattr(smoke.McpSession, "bearer", classmethod(lambda cls, b, k: _FakeMcp(FULL_TIER_TOOLS)))
    monkeypatch.setattr(smoke, "tool_json", lambda r: {"hits": []})
    hc = _KeyHC()
    run = _run(hc)
    run.gt = {"queries": {"known_answer": {"query": "q"}}}
    with redirect_stdout(io.StringIO()):
        smoke.area_mcp(run)
    tier = next(r for r in smoke.results if r["check"].startswith("search-tier key"))
    assert tier["ok"] is False and "kb_read_document" in tier["note"]
    assert hc.deleted == ["id1"], "the key must be deleted even when the checks fail"
    smoke.results.clear()
    monkeypatch.setattr(smoke.McpSession, "bearer", classmethod(lambda cls, b, k: _FakeMcp(SEARCH_TIER_TOOLS)))
    with redirect_stdout(io.StringIO()):
        smoke.area_mcp(run)
    assert next(r for r in smoke.results if r["check"].startswith("search-tier key"))["ok"] is True


def test_final_areas_run_after_a_fatal_stop_but_not_after_a_refusal():
    seen = []

    def final(run):
        seen.append("final")

    out = io.StringIO()
    with redirect_stdout(out):
        smoke.main(_run(), [("startup", _boom, True)], final=[("logs", final, False)])
    assert seen == ["final"]

    def refuse(run):
        raise smoke.Refused("not ours")

    with redirect_stdout(out):
        smoke.main(_run(), [("startup", refuse, True)], final=[("logs", final, False)])
    assert seen == ["final"], "the logs of a stack that is not ours are not read"


def test_summary_goes_to_the_file_when_one_is_given(tmp_path):
    out = io.StringIO()
    with redirect_stdout(out):
        code = smoke.main(_run(), [("a", _ok("a"), False)], final=[], summary_file=tmp_path / "s.json")
    assert code == 0 and "SUMMARY" not in out.getvalue()
    assert json.loads((tmp_path / "s.json").read_text())["exit"] == 0


# ── research, model availability, staging, logs ──────────────────────────────


class _ResearchHC:
    def __init__(self, detail: dict, events: list[dict]):
        self.detail, self.events = detail, events

    def wait_for_model_ready(self, model_id, *, timeout_s):
        pass

    def stream_research(self, question, *, timeout_s, **body):
        return "r1", self.events

    def request(self, method, path, **kw):
        assert (method, path) == ("GET", "/api/research/r1")
        return httpx.Response(200, json=self.detail)


_LEASE_NOTES = "## Search coverage\n- lease-agreement (3 passages)"
_GOOD = {
    "status": "completed",
    "report": "The lease renews for one further term of three years [1].",
    "notes": _LEASE_NOTES,
    "citations": [{"doc_id": "L1", "doc_title": "lease-agreement"}],
}


@pytest.mark.parametrize(
    ("detail", "events", "ok"),
    [
        (_GOOD, [{"type": "step"}, {"type": "done"}], True),
        # The coverage notes name the lease, but the report cites nothing: not a cited report.
        ({**_GOOD, "citations": []}, [{"type": "done"}], False),
        ({**_GOOD, "citations": [{"doc_id": "M1", "doc_title": "meeting-minutes"}]}, [{"type": "done"}], False),
        ({**_GOOD, "report": ""}, [{"type": "done"}], False),
        ({**_GOOD, "status": "failed"}, [{"type": "done"}], False),
        # The stream ended without a terminator.
        (_GOOD, [{"type": "step"}], False),
        (_GOOD, [{"type": "error"}], False),
    ],
)
def test_research_check_needs_a_report_that_cites_the_lease(detail, events, ok):
    run = _run(_ResearchHC(detail, events))
    run.by_name = {"lease-agreement.pdf": {"doc_id": "L1"}, "meeting-minutes.txt": {"doc_id": "M1"}}
    with redirect_stdout(io.StringIO()):
        smoke.area_research(run)
    result = next(r for r in smoke.results if r["check"] == "light research completes with a cited report")
    assert result["ok"] is ok, result


class _NoModelHC(_FakeHC):
    def request(self, method, path, **kw):
        self.calls.append((method, path))
        return httpx.Response(201 if path == "/api/setup" else 409)

    def login(self, email, password):
        pass

    def me(self):
        return {"role": "admin"}

    def wait_for_model_ready(self, model_id, *, timeout_s):
        raise AssertionError("must not wait for a model whose download never started")


def test_a_model_that_did_not_start_downloading_skips_ask_and_research():
    run = _run(_NoModelHC())
    with redirect_stdout(io.StringIO()):
        smoke.area_startup(run)
        smoke.area_ask(run)
        smoke.area_research(run)
    assert run.model_unavailable
    assert [(r["area"], r["check"], r["ok"]) for r in smoke.results if not r["ok"]] == [
        ("startup", "model download started (m)", False),
        ("ask", "skipped: model unavailable", False),
        ("research", "skipped: model unavailable", False),
    ]


def test_prepare_refuses_a_model_that_cannot_run_research(tmp_path, monkeypatch):
    from harbor_clerk.llm.models import MODELS

    # No curated model lacks Research today; one that did must be refused.
    no_research = dataclasses.replace(MODELS["qwen35-4b"], id="no-research", supports_research=False)
    monkeypatch.setitem(MODELS, "no-research", no_research)
    with pytest.raises(SystemExit, match="cannot run Research"):
        smoke.prepare(str(ROOT / ".env.example"), str(tmp_path), "no-research")


def test_fixtures_reach_the_watch_folder_only_complete(tmp_path, monkeypatch):
    watch, staging = tmp_path / "watch", tmp_path / "staging"
    watch.mkdir()
    staging.mkdir()
    run = _run()
    run.watch, run.staging = watch, staging
    target = watch / "smoke"

    class _Fixture:
        unsupported = False

    def fake_materialize(dest):
        dest.mkdir(parents=True)
        for name in ("a.pdf", "b.txt"):
            assert not target.exists(), "rendered into the live watch folder"
            (dest / name).write_text(name)
        return [_Fixture(), _Fixture()]

    renames = []
    real_rename = smoke.os.rename

    def spy_rename(src, dst):
        renames.append((sorted(p.name for p in pathlib.Path(src).iterdir()), pathlib.Path(dst).exists()))
        real_rename(src, dst)

    monkeypatch.setattr(smoke, "materialize", fake_materialize)
    monkeypatch.setattr(smoke.os, "rename", spy_rename)
    with redirect_stdout(io.StringIO()):
        expected = smoke.stage_fixtures(run)
    # One rename, of the whole folder with the HTML already in it, onto a target that did not exist.
    assert renames == [(["a.pdf", "b.txt", "headings-check.html"], False)]
    assert sorted(p.name for p in target.iterdir()) == ["a.pdf", "b.txt", "headings-check.html"]
    assert not (staging / "smoke").exists() and expected == 3


_T0 = "2026-12-11T19:00:00.000000000Z"
_HEALTHY = "2026-12-11T19:00:30.5+00:00"
_TIKA = "2026-12-11 19:00:05,000 ERROR harbor_clerk.api.routes.system Tika health check failed [ref 0a1b2c3d]: refused"


@pytest.mark.parametrize(
    "line",
    [
        'gateway-1  | 2026-12-11T19:01:00Z {"level":"error","logger":"http.log.error","msg":"dial tcp: refused"}',
        "postgres-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00 UTC [1] FATAL:  password authentication failed",
        "postgres-1  | 2026-12-11T19:01:00Z PANIC:  could not write to file",
        "app-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00,000 ERROR harbor_clerk.worker boom",
        "app-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00,000 CRITICAL harbor_clerk.worker boom",
        "app-1  | 2026-12-11T19:01:00Z Traceback (most recent call last):",
        "app-1  | 2026-12-11T19:01:00Z ERROR:    Exception in ASGI application",
        "llama-server-1  | 2026-12-11T19:01:00Z error: failed to load model",
        "tika-1  | 2026-12-11T19:01:00Z WARN  [main] Fatal: out of memory",
        # The Tika probe line after the stack was healthy is a real fault.
        f"app-1  | 2026-12-11T19:01:00Z {_TIKA}",
        # ...and so is the same line from a service other than app.
        f"worker-io-1  | {_T0} {_TIKA}",
    ],
)
def test_log_scan_flags(line):
    assert smoke.log_errors(line, healthy_at=_HEALTHY) == [line]


@pytest.mark.parametrize(
    "line",
    [
        "app-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00,000 INFO harbor_clerk.x finished with no error",
        'app-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00,000 INFO harbor_clerk.x result {"error": null}',
        "app-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00,000 INFO harbor_clerk.x errors=0 warnings=1",
        'gateway-1  | 2026-12-11T19:01:00Z {"level":"info","msg":"serving initial configuration"}',
        'app-1  | 2026-12-11T19:01:00Z INFO:     172.18.0.9:5000 - "GET /api/system/health HTTP/1.1" 200 OK',
        # Before the stack first reported healthy, Tika's JVM may not be listening yet.
        f"app-1  | {_T0} {_TIKA}",
    ],
)
def test_log_scan_passes(line):
    assert smoke.log_errors(line, healthy_at=_HEALTHY) == []


_WARN = "2026-12-11 19:01:00,000 WARNING harbor_clerk.worker.stages.summarize Summary generation failed for d1"
_ERR = "2026-12-11 19:01:00,000 ERROR harbor_clerk.llm.research Revision pass failed; keeping original draft"
_TB = [
    "Traceback (most recent call last):",
    '  File "/app/x.py", line 3, in f',
    "httpx.ConnectError: error: [Errno 111] Connection refused",
]


def _service_lines(service: str, ts: str, lines: list[str]) -> str:
    return "\n".join(f"{service}  | {ts} {ln}" for ln in lines)


def test_a_warning_with_its_traceback_passes():
    logs = _service_lines("worker-llm-1", "2026-12-11T19:01:00.100Z", [_WARN, *_TB])
    assert smoke.log_errors(logs) == []


def test_an_error_with_its_traceback_fails():
    logs = _service_lines("worker-llm-1", "2026-12-11T19:01:00.100Z", [_ERR, *_TB])
    hits = smoke.log_errors(logs)
    assert hits and _ERR in hits[0] and any("Traceback" in h for h in hits)


def test_a_traceback_later_than_a_warning_is_judged_on_its_own():
    # A crash's bare traceback after a WARNING record is not that record's.
    logs = _service_lines("worker-llm-1", "2026-12-11T19:01:00.100Z", [_WARN]) + "\n"
    logs += _service_lines("worker-llm-1", "2026-12-11T19:05:00.000Z", _TB)
    assert [h for h in smoke.log_errors(logs) if "Traceback" in h]


def test_a_warning_on_one_service_does_not_cover_another():
    logs = _service_lines("worker-llm-1", "2026-12-11T19:01:00.100Z", [_WARN]) + "\n"
    logs += _service_lines("worker-io-1", "2026-12-11T19:01:00.100Z", _TB)
    assert smoke.log_errors(logs)


def test_an_allowed_tika_record_takes_its_traceback_with_it():
    logs = _service_lines("app-1", _T0, [_TIKA, *_TB])
    assert smoke.log_errors(logs, healthy_at=_HEALTHY) == []


def test_tika_allowance_needs_a_healthy_time():
    line = f"app-1  | {_T0} {_TIKA}"
    assert smoke.log_errors(line) == [line]
    assert smoke.log_errors(line, healthy_at="not a time") == [line]


def test_area_logs_reads_saves_and_judges(tmp_path):
    run = _run()
    run.logs_dir = tmp_path
    bad = "app-1  | 2026-12-11T19:01:00Z 2026-12-11 19:01:00,000 ERROR harbor_clerk.worker boom"
    run.compose = [sys.executable, "-c", f"print({bad!r})"]
    with redirect_stdout(io.StringIO()):
        smoke.area_logs(run)
    assert [(r["check"], r["ok"]) for r in smoke.results] == [
        ("no Traceback, ERROR, CRITICAL, FATAL or PANIC line in any service's log", False)
    ]
    assert bad in (tmp_path / "compose.log").read_text()
    smoke.results.clear()
    run.compose = [sys.executable, "-c", "print('app-1  | 2026-12-11T19:01:00Z all good')"]
    with redirect_stdout(io.StringIO()):
        smoke.area_logs(run)
    assert [r["ok"] for r in smoke.results] == [True]


def test_area_logs_failing_to_read_is_one_fail_and_nothing_else(tmp_path):
    run = _run()
    run.compose = [sys.executable, "-c", "import sys; sys.stderr.write('no such project'); sys.exit(1)"]
    with redirect_stdout(io.StringIO()):
        smoke.area_logs(run)
    assert [(r["check"], r["ok"]) for r in smoke.results] == [("read the stack's logs", False)]
    assert "no such project" in smoke.results[0]["note"]


@pytest.mark.parametrize(
    ("res", "ok"),
    [
        ({"hits": [{"doc_title": "lease-agreement", "citation": "lease-agreement.pdf, p. 1"}]}, True),
        # The lease is named in the payload, but no hit is the lease.
        ({"hits": [{"doc_title": "meeting-minutes", "citation": "m"}], "discriminator_hint": "lease-agreement"}, False),
        ({"hits": [{"doc_title": "lease-agreement", "citation": None}]}, False),
        ({"hits": []}, False),
    ],
)
def test_mcp_search_check_needs_a_cited_hit_of_the_lease(monkeypatch, res, ok):
    monkeypatch.setattr(smoke.McpSession, "bearer", classmethod(lambda cls, b, k: _FakeMcp(SEARCH_TIER_TOOLS)))
    monkeypatch.setattr(smoke, "tool_json", lambda r: res)
    run = _run(_KeyHC())
    run.gt = {"queries": {"known_answer": {"query": "q"}}}
    with redirect_stdout(io.StringIO()):
        smoke.area_mcp(run)
    assert next(r for r in smoke.results if r["check"] == "kb_search returns cited hits")["ok"] is ok


# ── the client's research stream ─────────────────────────────────────────────


def _sse(*events: dict) -> bytes:
    return b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events)


def test_stream_research_returns_the_id_and_stops_at_done():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        body = _sse({"type": "step"}, {"type": "done"}, {"type": "after"})
        return httpx.Response(200, headers={"X-Research-Id": "r1"}, content=body)

    hc = HarborClerk("https://x", transport=httpx.MockTransport(handler))
    rid, events = hc.stream_research("why?", depth="light", timeout_s=30)
    assert rid == "r1" and [e["type"] for e in events] == ["step", "done"]
    assert seen["body"] == {"question": "why?", "depth": "light"}


def test_stream_research_raises_on_an_error_status():
    hc = HarborClerk("https://x", transport=httpx.MockTransport(lambda r: httpx.Response(409, text="busy")))
    with pytest.raises(httpx.HTTPStatusError, match="409"):
        hc.stream_research("why?", timeout_s=30)


def test_stream_research_stops_at_an_error_event():
    body = _sse({"type": "step"}, {"type": "error", "message": "x"}, {"type": "after"})
    hc = HarborClerk("https://x", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    rid, events = hc.stream_research("why?", timeout_s=30)
    assert rid is None and [e["type"] for e in events] == ["step", "error"]


def test_stream_research_returns_what_it_got_when_the_stream_just_ends():
    body = _sse({"type": "step"}, {"type": "step"})
    hc = HarborClerk("https://x", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    assert [e["type"] for e in hc.stream_research("why?", timeout_s=30)[1]] == ["step", "step"]


def test_stream_research_enforces_its_deadline(monkeypatch):
    import acceptance.hc_client as client

    # Only the client module's clock: time.monotonic itself stays real for httpx and pytest.
    clock = itertools.count(0.0, 100.0)
    monkeypatch.setattr(client, "time", types.SimpleNamespace(monotonic=lambda: next(clock), sleep=time.sleep))
    body = _sse({"type": "step"}, {"type": "step"}, {"type": "done"})
    hc = HarborClerk("https://x", transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body)))
    with pytest.raises(TimeoutError, match="exceeded 50s after 1 events"):
        hc.stream_research("why?", timeout_s=50)


def test_stream_research_refreshes_once_on_a_401():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(200, json={"access_token": "fresh"})
        if request.headers.get("Authorization") != "Bearer fresh":
            return httpx.Response(401, json={"detail": "expired"})
        return httpx.Response(200, headers={"X-Research-Id": "r2"}, content=_sse({"type": "done"}))

    hc = HarborClerk("https://x", transport=httpx.MockTransport(handler), bearer="stale")
    hc._session_user = True  # as after login()
    rid, events = hc.stream_research("why?", timeout_s=30)
    assert rid == "r2" and calls == ["/api/research", "/api/auth/refresh", "/api/research"]
    # Without a session to refresh, a 401 is an error at once.
    hc2 = HarborClerk("https://x", transport=httpx.MockTransport(handler), bearer="stale")
    with pytest.raises(httpx.HTTPStatusError, match="401"):
        hc2.stream_research("why?", timeout_s=30)


def test_module_imports_without_running():
    # Importing must not need the SMOKE_* environment or touch the network.
    assert "scripts.docker_smoke" in sys.modules and callable(smoke.main)
