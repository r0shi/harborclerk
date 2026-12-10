# scripts/test_corpora/runner/answer_eval.py
"""--mode answer-eval — run a frontier model through HC's MCP over a
ground-truth set and score answers for correctness / groundedness /
completeness against expert labels.

Mirrors retrieval_eval.py. Artifacts are model-keyed and reused by default:
  <workdir>/answer-eval/captures/<corpus>/<model>/<id>.json   (model+MCP run)
  <workdir>/answer-eval/verdicts/<corpus>/<model>/<id>.json   (judge verdict)
  <workdir>/answer-eval/reports/<label>/summary.json          (per-run report)
Regeneration is explicit: --refresh re-runs captures, --rejudge re-runs the
judge. The ground-truth set itself is a frozen, version-controlled file.

scope_folder_ids classification (Task 1): pre-ranking. A folder-scoped API key
restricts the candidate set before ranking — scope.apply_key_scope() builds the
in-scope doc-id set and search.py spreads Chunk.doc_id.in_(doc_ids) into both
the FTS and vector WHERE clauses ahead of ORDER BY/LIMIT. A scoped search over
the 3-corpus index is therefore equivalent to a single-corpus index.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path

import yaml

from scripts.test_corpora.runner import spend
from scripts.test_corpora.runner.answer_judge import JUDGE_MODEL, LEGACY_JUDGE_MODEL, AnswerJudge, AnswerVerdict

log = logging.getLogger("answer_eval")

GROUNDTRUTH_DIR = Path(__file__).resolve().parents[1] / "groundtruth"


@dataclasses.dataclass(frozen=True)
class GTItem:
    id: str
    question: str
    clause_category: str
    gold_doc: str
    answer_key: str | dict | None
    type: str


def load_groundtruth(path: Path) -> list[GTItem]:
    data = yaml.safe_load(path.read_text())
    items: list[GTItem] = []
    for i in data["items"]:
        ak = i.get("answer_key")
        qtype = i["type"]
        if qtype == "find":
            if not isinstance(ak, dict):
                raise ValueError(
                    f"find item {i['id']!r} answer_key must be a dict with count/all/sample, got {type(ak).__name__}"
                )
            missing = {"count", "all", "sample"} - set(ak)
            if missing:
                raise ValueError(f"find item {i['id']!r} missing required answer_key keys: {sorted(missing)}")
        items.append(
            GTItem(
                id=i["id"],
                question=i["question"],
                clause_category=i["clause_category"],
                gold_doc=i["gold_doc"],
                answer_key=ak,
                type=qtype,
            )
        )
    return items


def aggregate(rows: list[tuple[str, str, AnswerVerdict]]) -> dict:
    """rows = [(item_id, type, verdict)]. Means overall and by type."""

    def _means(group: list[AnswerVerdict]) -> dict:
        # Always returns the full four-key shape (zeros when the group is empty)
        # so callers — including the OVERALL log line — can index every key.
        n = len(group)
        return {
            "n": n,
            "correctness": sum(v.correctness for v in group) / n if n else 0.0,
            "groundedness": sum(v.groundedness for v in group) / n if n else 0.0,
            "completeness": sum(v.completeness for v in group) / n if n else 0.0,
        }

    by_type: dict[str, list[AnswerVerdict]] = {}
    for _id, qtype, v in rows:
        by_type.setdefault(qtype, []).append(v)
    return {
        "overall": _means([v for _, _, v in rows]),
        "by_type": {t: _means(g) for t, g in by_type.items()},
    }


def _cited_text(capture: dict) -> str:
    """Compact rendering of the cited evidence for the judge."""
    titles = capture.get("cited_doc_titles") or []
    transcript = capture.get("tool_transcript") or []
    lines = [f"cited docs: {', '.join(t for t in titles if t)}"]
    for call in transcript:
        lines.append(f"[{call.get('tool')}] {str(call.get('result_summary'))[:400]}")
    return "\n".join(lines)


def compute_coverage(cited: list[str], truth_all: list[str]) -> int:
    """Deterministic coverage score for `find` items, mapped to the 0–5 scale.

    `cited` is deduplicated on both branches so a verbose model that repeats
    the same citation in multiple sentences isn't penalized (or rewarded) more
    than a concise one for the same set of distinct claims.

    For `find`-negatives (``truth_all == []``): citing nothing is correct (5);
    each unique false-positive citation costs 1 point, floor 0.
    For `find` items with a non-empty truth: ``|cited ∩ truth| / |truth| * 5``,
    banker's-rounded to an int. Used by ``run()`` to override the judge's
    ``completeness`` for ``find`` items — see the answer-eval phase-2a design
    (Enron).
    """
    cited_unique = set(cited)
    if not truth_all:
        return max(0, 5 - len(cited_unique))
    overlap = len(cited_unique & set(truth_all))
    return round(overlap / len(truth_all) * 5)


def _cached_verdict(path: Path, judge_model: str) -> AnswerVerdict | None:
    """The stored verdict, if this judge made it. The cache is keyed by corpus and model, not by judge: a
    verdict from another judge, reused, would be reported under this one's name."""
    if not path.exists():
        return None
    try:
        verdict = AnswerVerdict(**json.loads(path.read_text()))
    except (json.JSONDecodeError, TypeError) as e:
        log.warning("  unreadable verdict %s (%s) — re-judging", path, e)
        return None
    made_by = verdict.judge_model or LEGACY_JUDGE_MODEL
    if made_by != judge_model:
        log.info("  %s was judged by %s, not %s — re-judging", path.name, made_by, judge_model)
        return None
    return verdict


def run(
    *,
    workdir: Path,
    corpus: str,
    model: str,
    label: str,
    api_base: str,
    refresh: bool,
    rejudge: bool,
    insecure: bool,
    ca_cert: Path | None = None,
    groundtruth_path: Path | None = None,
    capture_fn: Callable[[GTItem], dict] | None = None,
    judge: AnswerJudge | None = None,
    judge_model: str = JUDGE_MODEL,
) -> int:
    """Returns an exit code (0 = success). `capture_fn` and `judge` are
    injectable for tests; in production they default to a live model+MCP run
    and a live AnswerJudge."""
    gt_path = groundtruth_path or (GROUNDTRUTH_DIR / f"{corpus}.yaml")
    if not gt_path.exists():
        log.error("ground-truth set not found: %s", gt_path)
        return 2
    items = load_groundtruth(gt_path)
    log.info("loaded %d ground-truth items from %s", len(items), gt_path)

    # Refuse before spending anything, and before the Harbor Clerk login, if what is left to capture and
    # judge is estimated over the cap.
    cap_dir = workdir / "answer-eval" / "captures" / corpus / model
    ver_dir = workdir / "answer-eval" / "verdicts" / corpus / model
    from scripts.test_corpora.runner.providers.factory import model_is_cloud

    to_capture = sum(1 for i in items if refresh or not (cap_dir / f"{i.id}.json").exists())
    to_judge = sum(
        1 for i in items if refresh or rejudge or _cached_verdict(ver_dir / f"{i.id}.json", judge_model) is None
    )
    meter = spend.get_meter()
    estimate = meter.require_within_cap(
        [
            ("candidate_answer", model, to_capture if model_is_cloud(model) else 0),
            ("answer_judge", judge_model, to_judge),
        ]
    )
    log.info("cloud spend estimate: USD %.2f of %.2f", estimate, meter.cap_usd)

    # Build the model/judge clients before creating any output directories, so
    # a missing credential fails fast without leaving empty dirs behind.
    if capture_fn is None:
        capture_fn = _live_capture_fn(api_base=api_base, corpus=corpus, model=model, insecure=insecure, ca_cert=ca_cert)
    if judge is None:
        judge = AnswerJudge(model=judge_model)

    cap_dir.mkdir(parents=True, exist_ok=True)
    ver_dir.mkdir(parents=True, exist_ok=True)

    rows: list[tuple[str, str, AnswerVerdict]] = []
    for item in items:
        cap_path = cap_dir / f"{item.id}.json"
        capture: dict | None = None
        if cap_path.exists() and not refresh:
            try:
                capture = json.loads(cap_path.read_text())
            except json.JSONDecodeError as e:
                log.warning("  %s: unreadable capture %s (%s) — re-running", item.id, cap_path, e)
        if capture is None:
            log.info("capturing %s via model+MCP", item.id)
            capture = capture_fn(item)
            cap_path.write_text(json.dumps(capture, indent=2))

        ver_path = ver_dir / f"{item.id}.json"
        verdict: AnswerVerdict | None = None
        if not rejudge and not refresh:
            verdict = _cached_verdict(ver_path, judge_model)
        if verdict is None:
            verdict = judge.judge_answer(
                question=item.question,
                model_answer=capture.get("answer", ""),
                cited=_cited_text(capture),
                answer_key=item.answer_key,
                qtype=item.type,
            )
            if not verdict.judge_model:
                verdict = dataclasses.replace(verdict, judge_model=judge_model)
            if item.type == "find":
                truth_all = item.answer_key.get("all", []) if isinstance(item.answer_key, dict) else []
                coverage = compute_coverage(capture.get("cited_doc_titles", []) or [], truth_all)
                verdict = dataclasses.replace(
                    verdict,
                    completeness=coverage,
                    source={**verdict.source, "completeness": "deterministic"},
                )
            ver_path.write_text(json.dumps(dataclasses.asdict(verdict), indent=2))
        log.info(
            "  %s correctness=%d grounded=%d complete=%d",
            item.id,
            verdict.correctness,
            verdict.groundedness,
            verdict.completeness,
        )
        rows.append((item.id, item.type, verdict))

    summary = aggregate(rows)
    # Judge and spend travel with the scores: a report quotes them from here (ADR 0001, decision 6).
    summary["judge_model"] = judge_model
    summary["spend"] = meter.snapshot()
    report_dir = workdir / "answer-eval" / "reports" / label
    report_dir.mkdir(parents=True, exist_ok=True)
    (report_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    (report_dir / "detail.json").write_text(
        json.dumps([{"id": i, "type": t, **dataclasses.asdict(v)} for i, t, v in rows], indent=2)
    )
    o = summary["overall"]
    log.info(
        "OVERALL n=%d correctness=%.2f groundedness=%.2f completeness=%.2f",
        o["n"],
        o["correctness"],
        o["groundedness"],
        o["completeness"],
    )
    return 0


def _live_capture_fn(
    *, api_base: str, corpus: str, model: str, insecure: bool, ca_cert: Path | None = None
) -> Callable[[GTItem], dict]:
    """Build the production capture function: a model+MCP run per item.

    Cloud models (claude-*, gpt-*, o1-*, o3-*) talk to HC's MCP endpoint
    directly and drive the tool-use loop themselves. The MCP session MUST be
    authenticated with a corpus-scoped API key so HC's search is restricted to
    `corpus`: set HC_API_KEY to that scoped key. Falls back to a
    HC_USERNAME/HC_PASSWORD login, which yields an UNSCOPED (full-index)
    MCP session — correct only when `corpus` is the lone corpus loaded.

    Local HC-hosted models (qwen3-*, gemma4-*, phi4-*, deepseek-*, gpt-oss-*,
    smollm3-*, ...) live INSIDE HC and can't speak MCP themselves. We route
    them through HC's chat API instead, scoping the conversation by folder.
    That path needs admin auth (HC_USERNAME + HC_PASSWORD) because the
    PUT /chat/models/{id}/activate endpoint is admin-only.
    """
    from scripts.test_corpora.runner.client import HarborClerkClient, SyncMcpSession, tls_verify
    from scripts.test_corpora.runner.providers import make_provider
    from scripts.test_corpora.runner.providers.factory import model_is_cloud

    if model_is_cloud(model):
        mcp_url = os.environ.get("HC_MCP_URL") or f"{api_base}/mcp/mcp"
        token = os.environ.get("HC_API_KEY")
        if token:
            mcp = SyncMcpSession(
                url=mcp_url,
                headers={"Authorization": f"Bearer {token}"},
                verify=tls_verify(mcp_url, insecure=insecure, ca_cert=ca_cert),
            )
        else:
            user, password = os.environ.get("HC_USERNAME"), os.environ.get("HC_PASSWORD")
            if not (user and password):
                raise RuntimeError(
                    "answer-eval cloud path needs HC_API_KEY (a corpus-scoped key) or HC_USERNAME + HC_PASSWORD in the environment"
                )
            hc = HarborClerkClient(api_base, insecure=insecure, ca_cert=ca_cert)
            hc.login(user, password)
            if not hc.get_bearer_token():
                raise RuntimeError("HC login did not yield a bearer token — check HC_USERNAME / HC_PASSWORD")
            log.warning(
                "HC_API_KEY unset — using an unscoped login; search is NOT corpus-restricted, and a JWT is the "
                "signed-in human's view: folder labels fall back to on-disk names and pipeline errors keep their "
                "paths (an API key sees the agent view; see src/harbor_clerk/AGENTS.md, Paths over MCP)"
            )
            # A login token lasts 30 minutes; the session asks for the current one and re-logs in on a 401 (#681).
            mcp = SyncMcpSession(
                url=mcp_url,
                bearer=hc.get_bearer_token,
                refresh_bearer=hc.refresh_bearer_token,
                verify=tls_verify(mcp_url, insecure=insecure, ca_cert=ca_cert),
            )
        provider = make_provider(model, mcp_session=mcp, spend_kind="candidate_answer")
    else:
        # Local-model path — needs admin auth for PUT /chat/models/{id}/activate.
        user, password = os.environ.get("HC_USERNAME"), os.environ.get("HC_PASSWORD")
        if not (user and password):
            raise RuntimeError(
                "answer-eval local path needs HC_USERNAME + HC_PASSWORD in the environment "
                "(local models need admin auth for model activation)"
            )
        hc = HarborClerkClient(api_base, insecure=insecure, ca_cert=ca_cert)
        hc.login(user, password)
        provider = make_provider(model, hc_client=hc)

    def capture(item: GTItem) -> dict:
        # Per-question reset: AnthropicProvider/OpenAIProvider/LocalProvider all
        # store cited docs in `_cited`. A fresh dict per item keeps each
        # BaselineResult's cited_doc_ids scoped to that question's tool calls.
        provider._cited = {}
        res = provider.run_question(question=item.question, question_id=item.id, corpus=corpus)
        return dataclasses.asdict(res)

    return capture


def add_cli_args(p: argparse.ArgumentParser) -> None:
    """Register answer-eval-only flags. --label / --run-id / --workdir /
    --api-base / --corpora / --models / --insecure / --ca-cert already exist on the sweep
    parser (the last set via retrieval_eval.add_cli_args)."""
    g = p.add_argument_group("answer-eval (only with --mode answer-eval)")
    g.add_argument("--refresh", action="store_true", help="re-run model+MCP captures even if present")
    g.add_argument("--rejudge", action="store_true", help="re-run the judge even if verdicts are present")


def main_from_args(args: argparse.Namespace) -> int:
    corpus = args.corpora.split(",")[0].strip() if args.corpora else "cuad"
    model = args.models.split(",")[0].strip() if args.models else "claude-sonnet-4-6"
    if (args.corpora and "," in args.corpora) or (args.models and "," in args.models):
        log.warning(
            "answer-eval is single-corpus/single-model in phase 1; using corpus=%s model=%s, ignoring the rest",
            corpus,
            model,
        )
    label = getattr(args, "label", None)
    if not label:
        log.error("--label is required for --mode answer-eval")
        return 2
    return run(
        workdir=Path(args.workdir),
        corpus=corpus,
        model=model,
        label=label,
        api_base=args.api_base,
        refresh=args.refresh,
        rejudge=args.rejudge,
        insecure=args.insecure,
        ca_cert=getattr(args, "ca_cert", None),
        judge_model=getattr(args, "judge_model", JUDGE_MODEL),
    )
