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
        SMOKE_MODEL    the local model Ask and Research use
        SSL_CERT_FILE  the stack's Caddy root CA

`run` prints PASS/FAIL lines and always a JSON SUMMARY; it exits 1 on any FAIL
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
import string
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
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
    check("startup", f"model download started ({run.model})", r.status_code == 202, f"HTTP {r.status_code}")


def ocr_ran(det: dict[str, Any]) -> bool:
    """The document needed OCR and an OCR run finished. A skipped OCR stage is also an `ocr`
    job in `done` (pipeline._mark_skipped); only a real run sets progress_total, to the page
    count (worker/stages/ocr.py)."""
    jobs = [j for j in det.get("jobs", []) if j["stage"] == "ocr"]
    ran = [j for j in jobs if j["status"] == "done" and (j.get("progress_total") or 0) >= 1]
    return det.get("needs_ocr") is True and bool(ran)


def area_ingest(run: Run) -> None:
    hc = run.hc
    fixtures = materialize(run.dest)
    supported = [f for f in fixtures if not f.unsupported]
    # A Tika-extracted document with real headings: the outline must list them (Tika 4 silently drops them, #964).
    (run.dest / "headings-check.html").write_text(
        "<!doctype html><html><head><title>Headings check</title></head><body>"
        "<h1>Harbourside Lane operations</h1><p>Overview of the workshop.</p>"
        "<h2>Renewal terms</h2><p>The tenancy renews for three years.</p>"
        "<h2>Insurance</h2><p>Quotes are confirmed each spring.</p></body></html>",
        encoding="utf-8",
    )
    expected_files = len(supported) + 1
    print(f"rendered {len(fixtures)} fixtures ({len(supported)} supported) into {run.dest}", flush=True)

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
        check(
            "mcp",
            "kb_search returns cited hits",
            "lease-agreement" in blob and bool(hits) and all(h.get("citation") for h in hits),
            f"{len(hits)} hits, {len(blob)} bytes",
        )
        check("mcp", "no absolute path in the MCP payload", "/data/watch" not in blob)
    finally:
        hc.delete_api_key(key["key_id"])


def area_ask(run: Run) -> None:
    hc = run.hc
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


def area_research(run: Run) -> None:
    hc = run.hc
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
    report = json.dumps(detail)
    check(
        "research",
        "light research completes with a cited report",
        last.get("type") == "done" and detail.get("status") == "completed" and "lease-agreement" in report,
        f"last={last.get('type')} status={detail.get('status')} after {time.monotonic() - t0:.0f}s, "
        f"{len(events)} events, {len(report)} bytes",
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


def summary() -> dict[str, Any]:
    return {"passed": sum(r["ok"] for r in results), "failed": sum(not r["ok"] for r in results), "results": results}


def main(run: Run, areas: list[tuple[str, Callable[[Run], None], bool]] = AREAS) -> int:
    code = 1
    try:
        run_areas(run, areas)
        code = 0 if results and all(r["ok"] for r in results) else 1
    except Refused as e:
        check("startup", "this run's own fresh stack answers on the port", False, f"refusing: {e}")
        code = 2
    finally:
        print("SUMMARY " + json.dumps(summary()), flush=True)
    return code


def run_from_env() -> int:
    base = os.environ["SMOKE_BASE"]
    run = Run(
        hc=HarborClerk(base, verify=True, timeout=180),
        base=base,
        build=os.environ["SMOKE_BUILD"],
        creds=pathlib.Path(os.environ["SMOKE_CREDS"]).read_text().splitlines(),
        watch=pathlib.Path(os.environ["SMOKE_WATCH"]),
        model=os.environ["SMOKE_MODEL"],
    )
    return main(run)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["prepare"] and len(args) == 4:
        prepare(*args[1:])
    elif args == ["run"]:
        sys.exit(run_from_env())
    else:
        sys.exit("usage: python -m scripts.docker_smoke prepare EXAMPLE_ENV WORK_DIR MODEL_ID | run")
