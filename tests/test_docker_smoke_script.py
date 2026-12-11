"""Guards for scripts/docker-smoke.sh and scripts/docker_smoke.py.

The Docker smoke runs only by hand before a release, so nothing else notices
when it drifts from the acceptance client it borrows, from the API's request
models, or from docker-compose.yml, or when the shell script stops parsing.
These checks need no Docker.
"""

from __future__ import annotations

import ast
import base64
import inspect
import io
import json
import pathlib
import re
import shutil
import stat
import subprocess
import sys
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
    assert isinstance(ports, _Override) and ports == ["$PORT:443"]
    # Health echoes app's BUILD_HASH: the script's proof that the API on the port is this run's.
    assert override["app"]["environment"]["BUILD_HASH"] == "$BUILD_TAG"
    assert "./data/watch" not in SH.read_text()


def test_shell_script_is_scoped_to_its_own_project():
    text = SH.read_text()
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    compose_lines = [ln for ln in code if "docker compose" in ln and not ln.lstrip().startswith("echo ")]
    # Every Compose call goes through DC, which names this run's project.
    assert len(compose_lines) == 1 and compose_lines[0].startswith('DC=(docker compose -p "$PROJECT" '), compose_lines
    assert re.search(r'^PROJECT="hcsmoke-\$\(od -An -N4 -tx1 /dev/urandom', text, re.M), (
        "the project name is not unique"
    )
    # Teardown, like every other Compose call, goes through DC; there is no `down` before `up`.
    downs = [ln for ln in code if re.search(r"\bdown -v\b", ln)]
    assert len(downs) == 2 and all('"${DC[@]}"' in ln for ln in downs), downs
    assert text.index("down -v") > text.index("cleanup() {") and text.index("trap cleanup EXIT") > text.index("down -v")
    # Fails rather than carrying on: errexit, a checked `up`, a port check before it, bounded curls.
    assert "set -euo pipefail" in text
    assert re.search(r'^if ! "\$\{DC\[@\]\}" up -d ', text, re.M)
    # Once before the slow parts, and again after the build, right before `up`.
    assert text.index("port_free ||") < text.index("uv sync")
    assert text.index("for svc in") < text.rindex("port_free ||") < text.index("up -d")
    curls = [ln for ln in code if re.search(r"\bcurl\b", ln)]
    assert curls and all("--max-time" in ln for ln in curls), curls
    # The checkout's .venv is never synced: uv runs in a private environment.
    assert text.index('export UV_PROJECT_ENVIRONMENT="$WORK/venv"') < text.index("uv sync")


def test_shell_script_unsets_what_compose_interpolates():
    text = SH.read_text()
    assert "grep -oE '\\$\\{[A-Za-z_][A-Za-z0-9_]*'" in text and 'unset "$v"' in text
    # Before any variable of the script's own is set, so it cannot unset one of them.
    assert text.index('unset "$v"') < text.index("ROOT=")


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
        code = smoke.main(_run(), areas)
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
    monkeypatch.setattr(smoke, "run_areas", lambda run, areas: (_ for _ in ()).throw(KeyboardInterrupt()))
    out = io.StringIO()
    with redirect_stdout(out), pytest.raises(KeyboardInterrupt):
        smoke.main(_run(), [])
    assert "SUMMARY " in out.getvalue()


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


def test_module_imports_without_running():
    # Importing must not need the SMOKE_* environment or touch the network.
    assert "scripts.docker_smoke" in sys.modules and callable(smoke.main)
