"""Reranker regression check against the real bge-reranker-v2-m3 weights.

The reranker orders every search result. A dependency upgrade that shifts its
scores silently reorders results, and the stubbed service tests cannot see it.

``fixtures/bge_reranker_v2_m3_reference.json`` holds the scores for a few fixed
query/passage pairs, recorded under the versions named in its
``generated_with`` (on CPU, with the fp32 upcast the service applies). This test
scores the same pairs through the service's own ``/rerank`` path and requires
every score within ``SCORE_ATOL`` of the reference. Device noise is about 1e-6
(MPS against CPU); a real change in the model's arithmetic is far larger.

Opt-in: ``uv run --extra test pytest -m requires_models``. Point
``RERANKER_MODEL`` at a local copy of the weights (``macos/build/model/
bge-reranker-v2-m3`` after ``make``; fp16 on disk, upcast at load), or leave it
unset to use the Hub id. Skip or fail follows ``tests/real_weights.py``: with
no existing local path, it skips only offline (``HF_HUB_OFFLINE=1``, or no
network) when the Hub id is not cached; online, the weights are downloaded
(~2 GB). A local path that exists but will not load fails.

Regenerate the fixture only when the model itself changes, never to make an
upgrade pass: ``python -m tests.test_reranker_regression --write`` from
``embedder/``.
"""

import json
import os
import sys
from pathlib import Path

import pytest

from tests.real_weights import call_with_real_model

FIXTURE = Path(__file__).parent / "fixtures" / "bge_reranker_v2_m3_reference.json"
DEFAULT_MODEL = "BAAI/bge-reranker-v2-m3"
SCORE_ATOL = 1e-4

CASES = [
    {
        "query": "What is the notice period for terminating the lease?",
        "passages": [
            "The tenant may terminate this lease by giving the landlord ninety days' written notice.",
            "Rent is payable monthly in advance on the first day of each month.",
            "The landlord shall keep the roof and structural walls in good repair.",
        ],
    },
    {
        "query": "Quel est le délai de préavis pour résilier le bail ?",
        "passages": [
            "Le locataire peut résilier le bail moyennant un préavis écrit de trois mois.",
            "Le dépôt de garantie est restitué dans un délai de deux mois.",
            "The tenant may terminate this lease by giving the landlord ninety days' written notice.",
        ],
    },
]


def _model_name() -> str:
    return os.environ.get("RERANKER_MODEL", DEFAULT_MODEL)


def _rerank_reference_cases(monkeypatch) -> list:
    """POST every case to the service's ``/rerank`` with the real model loaded by its lifespan."""
    import embedder.reranker as rr

    def post_all(client):
        return [
            client.post(
                "/rerank",
                json={"query": c["query"], "passages": c["passages"], "top_k": len(c["passages"])},
            )
            for c in CASES
        ]

    saved = rr._model
    try:
        return call_with_real_model(monkeypatch, rr, _model_name(), post_all)
    finally:
        rr._model = saved


@pytest.mark.requires_models
def test_bge_reranker_scores_match_reference(monkeypatch):
    reference = json.loads(FIXTURE.read_text())
    assert [{"query": c["query"], "passages": c["passages"]} for c in reference["cases"]] == CASES, (
        "fixture cases drifted from CASES; regenerate deliberately"
    )
    responses = _rerank_reference_cases(monkeypatch)

    for case, r in zip(reference["cases"], responses, strict=True):
        assert r.status_code == 200, r.text
        entries = r.json()["scores"]
        assert sorted(e["index"] for e in entries) == list(range(len(case["passages"])))
        got = {e["index"]: e["score"] for e in entries}
        for i, want in enumerate(case["scores"]):
            assert got[i] == pytest.approx(want, abs=SCORE_ATOL), (
                f"score moved against {reference['generated_with']}: "
                f"query {case['query']!r}, passage {i}: {got[i]:.6f} vs {want:.6f}"
            )


def _write_fixture() -> None:
    import sentence_transformers
    import torch
    import transformers
    from sentence_transformers import CrossEncoder

    # CPU, with the service's fp32 upcast: the reference should not depend on the accelerator.
    model = CrossEncoder(_model_name(), device="cpu")
    model.model.float()
    cases = []
    for c in CASES:
        scores = model.predict([[c["query"], p] for p in c["passages"]], batch_size=4)
        cases.append({**c, "scores": [round(float(s), 7) for s in scores]})
    FIXTURE.parent.mkdir(exist_ok=True)
    FIXTURE.write_text(
        json.dumps(
            {
                "model": DEFAULT_MODEL,
                "generated_with": {
                    "torch": torch.__version__,
                    "transformers": transformers.__version__,
                    "sentence_transformers": sentence_transformers.__version__,
                    "device": "cpu",
                },
                "cases": cases,
            },
            ensure_ascii=False,
            indent=1,
        )
        + "\n"
    )
    print(f"wrote {FIXTURE}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        raise SystemExit("usage: python -m tests.test_reranker_regression --write")
    _write_fixture()
