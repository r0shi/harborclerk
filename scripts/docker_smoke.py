"""Scripted Docker release smoke (docs/release-smoke-test.md areas), reusing the
acceptance suite's client, fixtures and ground truth.

Run it through scripts/docker-smoke.sh, which builds a fresh Compose stack and
sets these:

    SMOKE_BASE     the stack's gateway, e.g. https://localhost:18443
    SMOKE_CREDS    file holding the throwaway admin's email and password, one per line
    SMOKE_WATCH    host directory mounted as /data/watch in the stack
    SMOKE_MODEL    the local model Ask and Research use
    SSL_CERT_FILE  the stack's Caddy root CA

Prints PASS/FAIL lines and a JSON summary; exits 1 on any FAIL.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys
import time

import httpx

from acceptance.fixtures.render import load_groundtruth, materialize
from acceptance.hc_client import HarborClerk, McpSession, tool_json

results: list[dict] = []
ID2NAME: dict[str, str] = {}
results: list[dict] = []


def check(area: str, name: str, ok: bool, note: str = "") -> bool:
    results.append({"area": area, "check": name, "ok": bool(ok), "note": note})
    print(f"{'PASS' if ok else 'FAIL'} [{area}] {name}{(' — ' + note) if note else ''}", flush=True)
    return bool(ok)


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def refresh_names(hc: HarborClerk) -> dict[str, dict]:
    """doc_id -> fixture file name (canonical_filename), as acceptance's Corpus.name_of does."""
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


def main() -> int:
    B = os.environ["SMOKE_BASE"]
    creds = pathlib.Path(os.environ["SMOKE_CREDS"]).read_text().splitlines()
    hc = HarborClerk(B, verify=True, timeout=180)
    h = hc.health()
    if h.get("build") != "dev":
        sys.exit(f"refusing: {B} is not the Docker stack (build={h.get('build')!r})")
    check("startup", "health", h.get("status") == "healthy", f"version {h.get('version')} build {h.get('build')}")
    hc.login(creds[0], creds[1])
    check("startup", "login + me", hc.me().get("role") == "admin")

    # ── Ingest: render the acceptance fixtures into a watched folder ──────────────
    gt = load_groundtruth()
    dest = pathlib.Path(os.environ["SMOKE_WATCH"]) / "smoke"
    fixtures = materialize(dest)
    supported = [f for f in fixtures if not f.unsupported]
    # A Tika-extracted document with real headings: the outline must list them (Tika 4 silently drops them, #964).
    (dest / "headings-check.html").write_text(
        "<!doctype html><html><head><title>Headings check</title></head><body>"
        "<h1>Harbourside Lane operations</h1><p>Overview of the workshop.</p>"
        "<h2>Renewal terms</h2><p>The tenancy renews for three years.</p>"
        "<h2>Insurance</h2><p>Quotes are confirmed each spring.</p></body></html>",
        encoding="utf-8",
    )
    EXPECTED_FILES = len(supported) + 1
    print(f"rendered {len(fixtures)} fixtures ({len(supported)} supported) into {dest}", flush=True)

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
                expected_files=EXPECTED_FILES,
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

    by_name = refresh_names(hc)
    scan = by_name.get("lease-agreement-scan.pdf")
    if scan:
        det = hc.get_document(scan["doc_id"])
        ocr_jobs = [j for j in det.get("jobs", []) if j["stage"] == "ocr"]
        check(
            "ingest",
            "scanned PDF went through OCR",
            any(j["status"] == "done" for j in ocr_jobs),
            f"pipeline_status={det.get('pipeline_status')}",
        )
    else:
        check("ingest", "scanned PDF went through OCR", False, f"not listed; names={sorted(by_name)[:12]}")

    hd = by_name.get("headings-check.html")
    outline = hc.document_outline(hd["doc_id"]) if hd else {}
    titles = [h.get("text") or h.get("title") or "" for h in (outline.get("headings") or [])]
    check(
        "ingest",
        "Tika-extracted HTML keeps its heading outline",
        any("Renewal terms" in x for x in titles) and any("Harbourside Lane operations" in x for x in titles),
        f"headings={titles}",
    )

    # ── Search and Find All ───────────────────────────────────────────────────────
    q = gt["queries"]
    r = hc.search(q["known_answer"]["query"])
    names = hit_names(r)
    check(
        "search",
        "known-answer query ranks the lease first",
        bool(names) and "lease-agreement" in names[0],
        f"top={names[:3]}",
    )
    check(
        "search",
        "every hit carries a citation",
        has_citation(r),
        f"{len(r.get('hits') or [])} hits",
    )
    # OCR-only text: the scan has no text layer, so a hit scoped to it proves the OCR text is indexed.
    scan_id = (by_name.get("lease-agreement-scan.pdf") or {}).get("doc_id")
    r = hc.search(q["known_answer"]["exact_phrase"], doc_ids=[scan_id]) if scan_id else {"hits": []}
    check(
        "search",
        "OCR-only text is retrievable (phrase found in the scanned PDF)",
        bool(r.get("hits")) and all(h["doc_id"] == scan_id and h.get("citation") for h in r["hits"]),
        f"{len(r.get('hits') or [])} scoped hit(s)",
    )
    r = hc.search(q["known_answer"]["exact_phrase"], limit=10)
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
    fa_docs = sorted({n for n in hit_names(fa)})
    check(
        "search",
        "Find All enumerates the expected set",
        set(fa_docs) == set(q["find_all"]["expected_docs"]) and all(r.get("citation") for r in fa["results"]),
        f"docs={fa_docs}",
    )

    # ── Documents: download a watched doc and an upload, byte-identical ──────────
    lease = by_name.get("lease-agreement.pdf")
    if lease:
        resp = hc.request("GET", f"/api/docs/{lease['doc_id']}/download")
        check(
            "documents",
            "watched PDF downloads byte-identical",
            resp.status_code == 200 and sha(resp.content) == sha((dest / "lease-agreement.pdf").read_bytes()),
            f"HTTP {resp.status_code}",
        )
    payload = (
        "Smoke upload " + time.strftime("%Y-%m-%d %H:%M:%S") + "\nThe quartermaster ledger lists forty-two crates.\n"
    ).encode()
    up = hc.request("POST", "/api/uploads", files=[("files", ("smoke-upload.txt", payload, "text/plain"))])
    up_ok = up.status_code == 200 and up.json()["files"][0]["status"] == "pending_confirmation"
    check("documents", "upload accepted", up_ok, f"HTTP {up.status_code} {up.text[:200] if not up_ok else ''}")
    if up_ok:
        conf = hc.request(
            "POST",
            "/api/uploads/confirm",
            json={"upload_id": up.json()["files"][0]["upload_id"], "action": "new_document"},
        )
        doc_id = conf.json().get("doc_id") if conf.status_code == 200 else None
        check("documents", "upload confirmed", bool(doc_id), f"HTTP {conf.status_code}")
        if doc_id:
            try:
                hc.wait_for_document_ready(doc_id, timeout_s=600)
                dl = hc.request("GET", f"/api/docs/{doc_id}/download")
                check(
                    "documents",
                    "upload indexed and downloads byte-identical",
                    dl.status_code == 200 and sha(dl.content) == sha(payload),
                    f"HTTP {dl.status_code}",
                )
                refresh_names(hc)
                r = hc.search("quartermaster ledger forty-two crates")
                check(
                    "search",
                    "uploaded text is searchable",
                    any("smoke-upload" in n for n in hit_names(r)),
                    f"hits={hit_names(r)[:3]}",
                )
            except Exception as e:  # noqa: BLE001
                check("documents", "upload indexed and downloads byte-identical", False, str(e)[:300])

    # ── MCP with a search-tier key ───────────────────────────────────────────────
    key = hc.create_api_key("smoke-search-key", permission_tier="search")
    raw = key.get("raw_key") or key.get("key") or key.get("api_key")
    key_id = key.get("key_id") or key.get("id")
    try:
        mcp = McpSession.bearer(B, raw)
        tools = mcp.list_tool_names()
        check("mcp", "search-tier key lists tools", "kb_search" in tools, f"{len(tools)} tools")
        res = tool_json(mcp.call_tool("kb_search", {"query": q["known_answer"]["query"]}))
        blob = json.dumps(res)
        check(
            "mcp",
            "kb_search returns cited hits",
            "lease-agreement" in blob and ("citation" in blob or "source" in blob),
            f"{len(blob)} bytes",
        )
        check("mcp", "no absolute path in the MCP payload", "/data/watch" not in blob)
    except Exception as e:  # noqa: BLE001
        check("mcp", "MCP session with a search-tier key", False, f"{type(e).__name__}: {str(e)[:300]}")
    finally:
        if key_id:
            hc.delete_api_key(key_id)

    # ── Ask and Research on the local model ──────────────────────────────────────
    hc.wait_for_model_ready(os.environ.get("SMOKE_MODEL", "qwen35-4b"), timeout_s=600)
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
    except Exception as e:  # noqa: BLE001
        check("ask", "Ask answers with a citation", False, f"{type(e).__name__}: {str(e)[:300]}")
    finally:
        hc.delete_conversation(conv)

    # Research streams SSE until a "done" (or "error") event; the id is in X-Research-Id.
    t0 = time.monotonic()
    events, rid, status_code = [], None, None
    try:
        with hc._http.stream(
            "POST",
            "/api/research",
            json={
                "question": "What do the lease agreement and the meeting minutes say about renewals and insurance?",
                "depth": "light",
                "time_limit_minutes": 15,
            },
            timeout=httpx.Timeout(connect=10, read=300, write=10, pool=10),
        ) as rs:
            status_code, rid = rs.status_code, rs.headers.get("X-Research-Id")
            for line in rs.iter_lines():
                if line.startswith("data: ") and line[6:].strip():
                    ev = json.loads(line[6:])
                    events.append(ev)
                    if ev.get("type") in ("done", "error"):
                        break
                if time.monotonic() - t0 > 1500:
                    break
    except Exception as e:  # noqa: BLE001
        events.append({"type": "client-error", "message": f"{type(e).__name__}: {e}"})
    check("research", "light research starts", status_code == 200 and bool(rid), f"HTTP {status_code}")
    last = events[-1] if events else {}
    det = hc.request("GET", f"/api/research/{rid}").json() if rid else {}
    report = json.dumps(det)
    check(
        "research",
        "light research completes with a cited report",
        last.get("type") == "done" and det.get("status") == "completed" and "lease-agreement" in report,
        f"last={last.get('type')} status={det.get('status')} after {time.monotonic() - t0:.0f}s, "
        f"{len(events)} events, {len(report)} bytes",
    )

    print(
        "SUMMARY "
        + json.dumps(
            {"passed": sum(r["ok"] for r in results), "failed": sum(not r["ok"] for r in results), "results": results}
        )
    )
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
