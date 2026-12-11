"""Scripted Docker release smoke (docs/release-smoke-test.md areas), reusing the
acceptance suite's client, fixtures and ground truth.

Run it through scripts/docker-smoke.sh, which builds a fresh Compose stack and
calls two subcommands:

    prepare EXAMPLE_ENV WORK_DIR MODEL_ID
        Writes WORK_DIR/smoke.env (from .env.example, with a fresh secret, master
        key and LLM_MODEL_FILE for MODEL_ID) and WORK_DIR/admin (a throwaway
        admin's email and password, one per line).

    run
        Sets up that admin on the stack, starts the model download, and runs the
        checks. Reads:

        SMOKE_BASE     the stack's gateway, e.g. https://localhost:18443
        SMOKE_BUILD    the BUILD_HASH the script gave this stack's `app`; health must echo it
        SMOKE_CREDS    the admin file `prepare` wrote
        SMOKE_WATCH    host directory mounted as /data/watch in the stack
        SMOKE_STAGING  a directory on the same filesystem, outside the mount, to render fixtures in
        SMOKE_MODEL    the local model Ask and Research use
        SMOKE_COMPOSE  the stack's `docker compose ...` command, one argument per line (for its logs)
        SMOKE_HEALTHY_AT  the Docker daemon's clock when the stack first reported healthy
        SMOKE_LOGS     directory to save the stack's logs in
        SMOKE_SUMMARY_FILE  where to write the summary JSON instead of printing it
        SSL_CERT_FILE  the stack's Caddy root CA

`run` prints PASS/FAIL lines and a JSON summary (`SUMMARY {...}`, or the file
docker-smoke.sh prints as the last line of its output); it exits 1 on any FAIL
and 2 when it refuses to touch the instance on SMOKE_BASE.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import secrets
import signal
import string
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from acceptance.fixtures.render import load_groundtruth, materialize
from acceptance.hc_client import HarborClerk, McpSession, tool_json

results: list[dict] = []
ID2NAME: dict[str, str] = {}

# Ask and Research wait for the model, which `run` starts downloading during startup;
# ingest usually covers most of it.
MODEL_READY_TIMEOUT_S = 1800


class Refused(Exception):
    """The instance on SMOKE_BASE is not this run's fresh stack: touch nothing."""


class Interrupted(BaseException):
    """SIGINT or SIGTERM: stop, and exit as the shell would (128 + the signal)."""

    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


def _on_signal(signum: int, frame: Any) -> None:
    # One interrupt is enough: a second (Ctrl-C reaches the whole process group, and
    # docker-smoke.sh passes the signal on as well) must not cut the summary short.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Interrupted(128 + signum)


def install_signal_handlers() -> None:
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)


# ── prepare ──────────────────────────────────────────────────────────────────


def make_admin_email() -> str:
    return f"smoke-{secrets.token_hex(4)}@example.com"


def make_admin_password() -> str:
    """A password `validate_password` always accepts: 24 random URL-safe characters
    (which may lack a digit or a case), plus one each of upper, lower and digit."""
    return (
        secrets.token_urlsafe(18)
        + secrets.choice(string.ascii_uppercase)
        + secrets.choice(string.ascii_lowercase)
        + secrets.choice(string.digits)
    )


def _set_line(env: str, key: str, value: str) -> str:
    """Replace the `KEY=` line of an env file; the key must already be there exactly once."""
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.M)
    if len(pattern.findall(env)) != 1:
        raise SystemExit(f".env.example must have exactly one {key}= line")
    return pattern.sub(lambda _: f"{key}={value}", env)


def render_env(example: str, *, model_file: str) -> str:
    """The stack's env file: .env.example with a fresh secret and master key, and the
    model llama-server serves set to the one the smoke downloads (docker-compose.yml
    reads LLM_MODEL_FILE for llama-server, `app` and `worker-llm` alike)."""
    env = _set_line(example, "SECRET_KEY", secrets.token_urlsafe(32))
    env = _set_line(env, "HARBOR_CLERK_MASTER_KEY", base64.b64encode(os.urandom(32)).decode())
    env = re.sub(r"^#?\s*LLM_MODEL_FILE=.*\n?", "", env, flags=re.M)
    return env.rstrip("\n") + f"\nLLM_MODEL_FILE={model_file}\n"


def model_file_for(model_id: str) -> str:
    from harbor_clerk.llm.models import MODELS, get_model

    model = get_model(model_id)
    if model is None:
        raise SystemExit(f"unknown SMOKE_MODEL {model_id!r}; curated ids: {', '.join(sorted(MODELS))}")
    if not model.supports_research:
        usable = sorted(m.id for m in MODELS.values() if m.supports_research)
        raise SystemExit(f"SMOKE_MODEL {model_id!r} cannot run Research, which the smoke checks; use one of {usable}")
    return model.filename


def _write_private(path: pathlib.Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


def prepare(example_env: str, work_dir: str, model_id: str) -> None:
    work = pathlib.Path(work_dir)
    env = render_env(pathlib.Path(example_env).read_text(), model_file=model_file_for(model_id))
    _write_private(work / "smoke.env", env)
    _write_private(work / "admin", f"{make_admin_email()}\n{make_admin_password()}\n")


# ── checks ───────────────────────────────────────────────────────────────────


def check(area: str, name: str, ok: bool, note: str = "") -> bool:
    results.append({"area": area, "check": name, "ok": bool(ok), "note": note})
    print(f"{'PASS' if ok else 'FAIL'} [{area}] {name}{(' — ' + note) if note else ''}", flush=True)
    return bool(ok)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def refresh_names(hc: HarborClerk) -> dict[str, dict]:
    """fixture file name (canonical_filename) -> document, as acceptance's Corpus.name_of does."""
    docs = hc.list_documents(limit=500)
    items = docs.get("items") or docs.get("documents") or []
    by_name = {}
    for d in items:
        nm = d.get("canonical_filename") or d.get("title") or ""
        ID2NAME[d["doc_id"]] = nm
        by_name[nm] = d
    return by_name


def hit_names(resp: dict) -> list[str]:
    hits = resp.get("hits") or resp.get("results") or []
    return [ID2NAME.get(h["doc_id"], h.get("doc_title", "?")) for h in hits]


def has_citation(resp: dict) -> bool:
    hits = resp.get("hits") or resp.get("results") or []
    return bool(hits) and all(h.get("citation") for h in hits)


@dataclass
class Run:
    hc: HarborClerk
    base: str
    build: str
    creds: list[str]
    watch: pathlib.Path
    model: str
    gt: dict[str, Any] = field(default_factory=load_groundtruth)
    by_name: dict[str, dict] = field(default_factory=dict)
    staging: pathlib.Path | None = None
    compose: list[str] = field(default_factory=list)
    healthy_at: str = ""
    logs_dir: pathlib.Path | None = None
    # Set when the model download did not start: Ask and Research then FAIL at once instead of waiting.
    model_unavailable: bool = False

    @property
    def dest(self) -> pathlib.Path:
        return self.watch / "smoke"

    def names(self) -> dict[str, dict]:
        if not self.by_name:
            self.by_name = refresh_names(self.hc)
        return self.by_name


def area_startup(run: Run) -> None:
    hc = run.hc
    h = hc.health()
    # app's BUILD_HASH is this run's tag (docker-smoke.sh), so another instance on the port cannot pass.
    if h.get("build") != run.build:
        raise Refused(f"{run.base} reports build {h.get('build')!r}, not this run's {run.build!r}")
    check("startup", "health", h.get("status") == "healthy", f"version {h.get('version')} build {h.get('build')}")
    if not hc.setup_status().get("needs_setup"):
        raise Refused(f"{run.base} already has users; the smoke only sets up a fresh stack")
    r = hc.request("POST", "/api/setup", json={"email": run.creds[0], "password": run.creds[1]})
    # A successful setup answers with the admin's tokens: never echo that body. A refusal's
    # body is the reason, and carries no secret.
    note = f"HTTP {r.status_code}" + ("" if r.status_code == 201 else f" {r.text[:200]}")
    if not check("startup", "admin setup", r.status_code == 201, note):
        raise RuntimeError("cannot continue without the admin")
    hc.login(run.creds[0], run.creds[1])
    check("startup", "login + me", hc.me().get("role") == "admin")
    r = hc.request("POST", f"/api/chat/models/{run.model}/download")
    if not check("startup", f"model download started ({run.model})", r.status_code == 202, f"HTTP {r.status_code}"):
        run.model_unavailable = True


def ocr_ran(det: dict[str, Any]) -> bool:
    """The document needed OCR and an OCR run finished. A skipped OCR stage is also an `ocr`
    job in `done` (pipeline._mark_skipped); only a real run sets progress_total, to the page
    count (worker/stages/ocr.py)."""
    jobs = [j for j in det.get("jobs", []) if j["stage"] == "ocr"]
    ran = [j for j in jobs if j["status"] == "done" and (j.get("progress_total") or 0) >= 1]
    return det.get("needs_ocr") is True and bool(ran)


def stage_fixtures(run: Run) -> int:
    """Render every fixture in the staging directory, then move the folder into the watch root
    in one rename, so the watcher's discovery and initial scan never see it half-written
    (acceptance renders before registering the folder for the same reason). Returns how many
    files the folder's ingest must finalize."""
    if run.staging is None:
        raise RuntimeError("no staging directory (SMOKE_STAGING)")
    staged = run.staging / run.dest.name
    fixtures = materialize(staged)
    supported = [f for f in fixtures if not f.unsupported]
    # A Tika-extracted document with real headings: the outline must list them (Tika 4 silently drops them, #964).
    (staged / "headings-check.html").write_text(
        "<!doctype html><html><head><title>Headings check</title></head><body>"
        "<h1>Harbourside Lane operations</h1><p>Overview of the workshop.</p>"
        "<h2>Renewal terms</h2><p>The tenancy renews for three years.</p>"
        "<h2>Insurance</h2><p>Quotes are confirmed each spring.</p></body></html>",
        encoding="utf-8",
    )
    os.rename(staged, run.dest)  # same filesystem: atomic, and it fails rather than merge into an existing folder
    print(f"rendered {len(fixtures)} fixtures ({len(supported)} supported) into {run.dest}", flush=True)
    return len(supported) + 1


def area_ingest(run: Run) -> None:
    hc = run.hc
    expected_files = stage_fixtures(run)

    folder = None
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline and folder is None:
        folder = next((f for f in hc.folder_list() if f.get("path") == "/data/watch/smoke"), None)
        if folder is None:
            time.sleep(3)
    check("ingest", "folder auto-discovered under WATCH_ROOT", folder is not None)
    if folder:
        t0 = time.monotonic()
        try:
            progress = hc.wait_for_folder_ingest(
                folder["folder_id"] if "folder_id" in folder else folder["id"],
                expected_files=expected_files,
                timeout_s=1800,
            )
            check(
                "ingest",
                "every supported fixture finalized, no stage errors",
                True,
                f"{progress['completed_files']} files in {time.monotonic() - t0:.0f}s",
            )
        except Exception as e:  # noqa: BLE001
            check("ingest", "every supported fixture finalized, no stage errors", False, str(e)[:400])

    run.by_name = refresh_names(hc)
    scan = run.by_name.get("lease-agreement-scan.pdf")
    if scan:
        det = hc.get_document(scan["doc_id"])
        ocr_jobs = [j for j in det.get("jobs", []) if j["stage"] == "ocr"]
        check(
            "ingest",
            "scanned PDF went through OCR",
            ocr_ran(det),
            f"needs_ocr={det.get('needs_ocr')} ocr jobs="
            f"{[(j['status'], j.get('progress_current'), j.get('progress_total')) for j in ocr_jobs]}",
        )
    else:
        check("ingest", "scanned PDF went through OCR", False, f"not listed; names={sorted(run.by_name)[:12]}")

    hd = run.by_name.get("headings-check.html")
    outline = hc.document_outline(hd["doc_id"]) if hd else {}
    titles = [h.get("text") or h.get("title") or "" for h in (outline.get("headings") or [])]
    check(
        "ingest",
        "Tika-extracted HTML keeps its heading outline",
        any("Renewal terms" in x for x in titles) and any("Harbourside Lane operations" in x for x in titles),
        f"headings={titles}",
    )


def area_search(run: Run) -> None:
    hc, q, by_name = run.hc, run.gt["queries"], run.names()
    r = hc.search(q["known_answer"]["query"])
    names = hit_names(r)
    check(
        "search",
        "known-answer query ranks the lease first",
        bool(names) and "lease-agreement" in names[0],
        f"top={names[:3]}",
    )
    check("search", "every hit carries a citation", has_citation(r), f"{len(r.get('hits') or [])} hits")
    # OCR-only text: the scan has no text layer, so a hit that literally contains the phrase
    # (text_contains, as acceptance C3) proves the OCR text is indexed. Scoping alone would not:
    # the vector leg returns the scan's nearest chunks whatever they say.
    phrase = q["known_answer"]["exact_phrase"]
    scan_id = (by_name.get("lease-agreement-scan.pdf") or {}).get("doc_id")
    r = hc.search(phrase, doc_ids=[scan_id], text_contains=phrase) if scan_id else {"hits": []}
    check(
        "search",
        "OCR-only text is retrievable (phrase found in the scanned PDF)",
        bool(r.get("hits")) and all(h["doc_id"] == scan_id and h.get("citation") for h in r["hits"]),
        f"{len(r.get('hits') or [])} scoped hit(s)",
    )
    r = hc.search(phrase, k=10)
    check(
        "search",
        "scan ranks in the unscoped top 10 for its phrase",
        "lease-agreement-scan.pdf" in hit_names(r),
        f"top10={hit_names(r)}",
    )
    r = hc.search(q["french"]["query"])
    check(
        "search",
        "bilingual: French query finds the French fixture",
        bool(hit_names(r)) and q["french"]["expected_top"] in hit_names(r)[0],
        f"top={hit_names(r)[:3]}",
    )
    fa = hc.find_all(q["find_all"]["phrase"], text_contains=q["find_all"]["phrase"], presentation="full")
    fa_docs = sorted(set(hit_names(fa)))
    check(
        "search",
        "Find All enumerates the expected set",
        set(fa_docs) == set(q["find_all"]["expected_docs"]) and has_citation(fa),
        f"docs={fa_docs}",
    )


def area_documents(run: Run) -> None:
    hc = run.hc
    lease = run.names().get("lease-agreement.pdf")
    resp = hc.request("GET", f"/api/docs/{lease['doc_id']}/download") if lease else None
    check(
        "documents",
        "watched PDF downloads byte-identical",
        resp is not None
        and resp.status_code == 200
        and sha(resp.content) == sha((run.dest / "lease-agreement.pdf").read_bytes()),
        f"HTTP {resp.status_code}" if resp is not None else "lease-agreement.pdf not listed",
    )
    payload = (
        "Smoke upload " + time.strftime("%Y-%m-%d %H:%M:%S") + "\nThe quartermaster ledger lists forty-two crates.\n"
    ).encode()
    up = hc.request("POST", "/api/uploads", files=[("files", ("smoke-upload.txt", payload, "text/plain"))])
    up_ok = up.status_code == 200 and up.json()["files"][0]["status"] == "pending_confirmation"
    if not check("documents", "upload accepted", up_ok, f"HTTP {up.status_code} {up.text[:200] if not up_ok else ''}"):
        return
    conf = hc.request(
        "POST",
        "/api/uploads/confirm",
        json={"upload_id": up.json()["files"][0]["upload_id"], "action": "new_document"},
    )
    doc_id = conf.json().get("doc_id") if conf.status_code == 200 else None
    if not check("documents", "upload confirmed", bool(doc_id), f"HTTP {conf.status_code}"):
        return
    hc.wait_for_document_ready(doc_id, timeout_s=600)
    dl = hc.request("GET", f"/api/docs/{doc_id}/download")
    check(
        "documents",
        "upload indexed and downloads byte-identical",
        dl.status_code == 200 and sha(dl.content) == sha(payload),
        f"HTTP {dl.status_code}",
    )
    run.by_name = refresh_names(hc)
    r = hc.search("quartermaster ledger forty-two crates")
    check(
        "search",
        "uploaded text is searchable",
        any("smoke-upload" in n for n in hit_names(r)),
        f"hits={hit_names(r)[:3]}",
    )


def area_mcp(run: Run) -> None:
    from harbor_clerk.api.scope import SEARCH_TIER_TOOLS

    hc, q = run.hc, run.gt["queries"]
    key = hc.create_api_key("smoke-search-key", permission_tier="search")
    try:
        mcp = McpSession.bearer(run.base, key["raw_key"])
        tools = set(mcp.list_tool_names())
        # Exactly the search tier: a read- or full-tier tool here means tier enforcement broke.
        check(
            "mcp",
            "search-tier key lists exactly the search-tier tools",
            tools == SEARCH_TIER_TOOLS,
            f"extra={sorted(tools - SEARCH_TIER_TOOLS)} missing={sorted(SEARCH_TIER_TOOLS - tools)}",
        )
        res = tool_json(mcp.call_tool("kb_search", {"query": q["known_answer"]["query"]}))
        blob = json.dumps(res)
        hits = (res.get("hits") or []) if isinstance(res, dict) else []
        # A hit of the lease itself, not the name anywhere in the payload (a hint or note can carry it).
        lease_hits = [h for h in hits if "lease-agreement" in f"{h.get('doc_title')} {h.get('citation')}"]
        check(
            "mcp",
            "kb_search returns cited hits",
            bool(lease_hits) and all(h.get("citation") for h in hits),
            f"{len(hits)} hits, {len(lease_hits)} of the lease, {len(blob)} bytes",
        )
        check("mcp", "no absolute path in the MCP payload", "/data/watch" not in blob)
    finally:
        hc.delete_api_key(key["key_id"])


def area_ask(run: Run) -> None:
    hc = run.hc
    if _model_unavailable(run, "ask"):
        return
    hc.wait_for_model_ready(run.model, timeout_s=MODEL_READY_TIMEOUT_S)
    conv = hc.create_conversation("smoke ask")
    try:
        t0 = time.monotonic()
        events = hc.stream_ask(
            conv, "What is the renewal term in the lease agreement? Cite the document.", timeout_s=900
        )
        done = next((e for e in reversed(events) if e.get("type") == "done"), {})
        cites = ((done.get("rag_context") or {}).get("citations")) or []
        text = "".join(e.get("content", "") for e in events if e.get("type") in ("token", "delta", "content"))
        check(
            "ask",
            "Ask answers with a citation",
            bool(done) and bool(cites),
            f"{len(cites)} citation(s) in {time.monotonic() - t0:.0f}s; answer≈{text[:120]!r}",
        )
    finally:
        hc.delete_conversation(conv)


def _model_unavailable(run: Run, area: str) -> bool:
    if run.model_unavailable:
        check(area, "skipped: model unavailable", False, f"the {run.model} download did not start")
    return run.model_unavailable


def area_research(run: Run) -> None:
    hc = run.hc
    if _model_unavailable(run, "research"):
        return
    hc.wait_for_model_ready(run.model, timeout_s=MODEL_READY_TIMEOUT_S)
    t0 = time.monotonic()
    rid, events = hc.stream_research(
        "What do the lease agreement and the meeting minutes say about renewals and insurance?",
        depth="light",
        time_limit_minutes=15,
        timeout_s=1500,
    )
    check("research", "light research starts", bool(rid), f"id {rid}")
    last = events[-1] if events else {}
    det = hc.request("GET", f"/api/research/{rid}") if rid else None
    detail = det.json() if det is not None and det.status_code == 200 else {}
    report = detail.get("report") or ""
    citations = detail.get("citations") or []
    # The report itself, and a citation of a lease fixture: not a substring of the whole detail,
    # whose notes list every matched document's title whether or not the report cites it.
    lease_ids = {d["doc_id"] for n, d in run.names().items() if n.startswith("lease-agreement")}
    cites_lease = [c for c in citations if c.get("doc_id") in lease_ids or "lease-agreement" in json.dumps(c)]
    check(
        "research",
        "light research completes with a cited report",
        last.get("type") == "done"
        and detail.get("status") == "completed"
        and bool(report.strip())
        and bool(cites_lease),
        f"last={last.get('type')} status={detail.get('status')} after {time.monotonic() - t0:.0f}s, "
        f"{len(events)} events, report {len(report)} chars, {len(citations)} citation(s), "
        f"{len(cites_lease)} of the lease",
    )


# ── logs ─────────────────────────────────────────────────────────────────────

# Outside a Python log record: a level marker in any case (Caddy's JSON `"level":"error"`,
# Postgres `FATAL:`/`PANIC:`, `error:` from a C++ or Go binary), any upper-case level word
# (Java's format), and any traceback (a crash that never became a log record). Not every
# lower-case "error" word: a message may say "no error".
_ERROR_ANY_CASE = re.compile(
    r"traceback|\"level\"\s*:\s*\"(?:error|critical|fatal|panic)\"|\b(?:error|critical|fatal|panic)\b\s*:", re.I
)
_ERROR_UPPER = re.compile(r"\b(?:ERROR|CRITICAL|FATAL|PANIC)\b")

# The one allowed error line, and only before the stack first reported healthy. Tika has no
# healthcheck and nothing waits for it, so until its JVM listens, every /api/system/health call
# (app's own Docker healthcheck, the script's poll) logs this through error_text.public_error.
# After the stack has reported healthy, a failed Tika probe is a real fault and fails the run.
_TIKA_NOT_READY = re.compile(r" ERROR harbor_clerk\.api\.routes\.system Tika health check failed \[ref [0-9a-f]{8}\]: ")
# `docker compose logs --timestamps`: "<service>  | <RFC 3339 time> <message>".
_COMPOSE_LINE = re.compile(r"^(?P<service>\S+)\s+\|\s(?P<ts>\d{4}-\d\d-\d\dT\S+)\s(?P<msg>.*)$")
_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$")


def parse_ts(text: str) -> datetime | None:
    """An RFC 3339 time with up to nanoseconds (Docker's), or None."""
    m = _TS.match(text.strip())
    if not m:
        return None
    frac = (m.group(2) or "")[:6].ljust(6, "0")
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    return datetime.fromisoformat(f"{m.group(1)}.{frac}{zone}")


# A Python log record's first line, in our format (log_setup.py: "%(asctime)s %(levelname)s
# %(name)s %(message)s") or uvicorn's ("LEVEL:     message"). The record's level decides: a
# handled fallback logged at WARNING with exc_info (summarize's "Summary generation failed",
# "Doc type classification failed") is tolerated by design, and its traceback with it.
_PY_RECORD = re.compile(
    r"^(?:\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} (?P<level>DEBUG|INFO|WARNING|ERROR|CRITICAL) "
    r"|(?P<uvicorn>DEBUG|INFO|WARNING|ERROR|CRITICAL):\s)"
)
_FAILING_LEVELS = frozenset({"ERROR", "CRITICAL"})
# A record and its traceback are one write, so their lines carry the same time to within
# milliseconds. A line from later is not part of the record: a crash's bare traceback printed
# after a WARNING is judged on its own.
_RECORD_SPAN = timedelta(seconds=1)


def is_error_line(text: str) -> bool:
    return bool(_ERROR_ANY_CASE.search(text) or _ERROR_UPPER.search(text))


def log_errors(logs: str, *, healthy_at: str = "") -> list[str]:
    """The lines of `docker compose logs --timestamps` output that fail the run.

    A Python record fails on its level (ERROR or CRITICAL), and so do the lines written with
    it (its traceback). Every other line fails on `is_error_line`."""
    healthy = parse_ts(healthy_at) if healthy_at else None
    hits: list[str] = []
    # service -> (level, time) of its last Python record; level "allowed" for an allowed one
    last: dict[str, tuple[str, datetime | None]] = {}
    for line in logs.splitlines():
        m = _COMPOSE_LINE.match(line)
        if not m:
            if is_error_line(line):
                hits.append(line)
            continue
        service, ts, msg = m.group("service"), parse_ts(m.group("ts")), m.group("msg")
        record = _PY_RECORD.match(msg)
        if record:
            level = record.group("level") or record.group("uvicorn")
            if (
                level in _FAILING_LEVELS
                and healthy
                and ts is not None
                and ts < healthy
                and service.startswith("app-")
                and _TIKA_NOT_READY.search(" " + msg)
            ):
                level = "allowed"
            last[service] = (level, ts)
            if level in _FAILING_LEVELS:
                hits.append(line)
            continue
        level, at = last.get(service, ("", None))
        if level and ts is not None and at is not None and ts - at <= _RECORD_SPAN:
            if level in _FAILING_LEVELS and is_error_line(msg):
                hits.append(line)
            continue
        if is_error_line(msg):
            hits.append(line)
    return hits


def area_logs(run: Run) -> None:
    if not run.compose:
        raise RuntimeError("no compose command (SMOKE_COMPOSE)")
    proc = subprocess.run(
        [*run.compose, "logs", "--no-color", "--timestamps"], capture_output=True, text=True, timeout=600
    )
    if run.logs_dir is not None:
        (run.logs_dir / "compose.log").write_text(proc.stdout + proc.stderr)
    if proc.returncode != 0:
        check("logs", "read the stack's logs", False, f"exit {proc.returncode}: {proc.stderr.strip()[-300:]}")
        return
    hits = log_errors(proc.stdout, healthy_at=run.healthy_at)
    for line in hits[:20]:
        print(f"   {line[:300]}", flush=True)
    check(
        "logs",
        "no Traceback, ERROR, CRITICAL, FATAL or PANIC line in any service's log",
        not hits,
        f"{len(hits)} line(s)" if hits else "",
    )


# (area, function, fatal): a fatal area's failure stops the run, since every later area needs it.
AREAS: list[tuple[str, Callable[[Run], None], bool]] = [
    ("startup", area_startup, True),
    ("ingest", area_ingest, False),
    ("search", area_search, False),
    ("documents", area_documents, False),
    ("mcp", area_mcp, False),
    ("ask", area_ask, False),
    ("research", area_research, False),
]
# Run after AREAS whatever happened there, except a refusal: the logs show why an area failed.
FINAL_AREAS: list[tuple[str, Callable[[Run], None], bool]] = [("logs", area_logs, False)]


def run_areas(run: Run, areas: list[tuple[str, Callable[[Run], None], bool]]) -> None:
    """Run each area; an exception becomes a FAIL for that area and the next area runs.
    `Refused` stops everything, as does a failure in a fatal area."""
    for name, fn, fatal in areas:
        try:
            fn(run)
        except Refused:
            raise
        except Exception as e:  # noqa: BLE001
            check(name, "area ran to completion", False, f"{type(e).__name__}: {str(e)[:400]}")
            if fatal:
                print(f"stopping: the {name} area failed and every later area depends on it", flush=True)
                return


def summary(code: int) -> dict[str, Any]:
    return {
        "passed": sum(r["ok"] for r in results),
        "failed": sum(not r["ok"] for r in results),
        "exit": code,
        "results": results,
    }


def main(
    run: Run,
    areas: list[tuple[str, Callable[[Run], None], bool]] = AREAS,
    final: list[tuple[str, Callable[[Run], None], bool]] = FINAL_AREAS,
    summary_file: pathlib.Path | None = None,
) -> int:
    """Run the areas and return the exit code. The summary is always written: to
    `summary_file` (docker-smoke.sh prints it as its last line), else as a `SUMMARY` line."""
    code = 1
    try:
        run_areas(run, areas)
        run_areas(run, final)
        code = 0 if results and all(r["ok"] for r in results) else 1
    except Refused as e:
        check("startup", "this run's own fresh stack answers on the port", False, f"refusing: {e}")
        code = 2
    except KeyboardInterrupt:
        check("run", "ran to the end", False, "interrupted (SIGINT)")
        code = 130
    except Interrupted as e:
        check("run", "ran to the end", False, f"interrupted (exit {e.code})")
        code = e.code
    finally:
        line = json.dumps(summary(code))
        if summary_file is not None:
            summary_file.write_text(line)
            print(f"== checks: {sum(r['ok'] for r in results)} passed, {sum(not r['ok'] for r in results)} failed")
        else:
            print("SUMMARY " + line, flush=True)
    return code


def run_from_env() -> int:
    base = os.environ["SMOKE_BASE"]
    env = os.environ
    run = Run(
        hc=HarborClerk(base, verify=True, timeout=180),
        base=base,
        build=env["SMOKE_BUILD"],
        creds=pathlib.Path(env["SMOKE_CREDS"]).read_text().splitlines(),
        watch=pathlib.Path(env["SMOKE_WATCH"]),
        model=env["SMOKE_MODEL"],
        staging=pathlib.Path(env["SMOKE_STAGING"]),
        compose=env["SMOKE_COMPOSE"].splitlines(),
        healthy_at=env.get("SMOKE_HEALTHY_AT", ""),
        logs_dir=pathlib.Path(env["SMOKE_LOGS"]) if env.get("SMOKE_LOGS") else None,
    )
    summary_file = env.get("SMOKE_SUMMARY_FILE")
    install_signal_handlers()
    return main(run, summary_file=pathlib.Path(summary_file) if summary_file else None)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["prepare"] and len(args) == 4:
        prepare(*args[1:])
    elif args == ["run"]:
        sys.exit(run_from_env())
    else:
        sys.exit("usage: python -m scripts.docker_smoke prepare EXAMPLE_ENV WORK_DIR MODEL_ID | run")
