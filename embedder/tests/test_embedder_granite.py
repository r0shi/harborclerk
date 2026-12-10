"""Embedding regression check against the real Granite-R2 weights.

Every chunk in an existing database was embedded by some earlier torch /
transformers / sentence-transformers. A dependency upgrade that shifts the
vectors silently degrades retrieval for every stored document: new queries no
longer land where old passages were put. Nothing else catches it, because the
app tests stub the model.

``fixtures/granite_r2_reference.json`` holds the vectors for a few fixed texts,
recorded under the versions named in its ``generated_with``. This test embeds
the same texts through the service's own ``/embed`` path and requires the same
dimension and a cosine similarity of at least ``MIN_COSINE`` per text. The
bound leaves room for device noise (MPS against CPU measured 0.99998) but not
for a real change in the model's arithmetic.

Opt-in: ``uv run --extra test pytest -m requires_models``. Point
``EMBED_MODEL`` at a local copy of the weights (``macos/build/model/
granite-embedding-311m-multilingual-r2`` after ``make``), or leave it unset to
use the Hub id. The skip rule is ``tests/real_weights.py``: with no existing
local path, the test skips only offline (``HF_HUB_OFFLINE=1``, or no network)
when the Hub id is not cached; online, SentenceTransformer downloads the
weights (~600 MB) and the test runs. When ``EMBED_MODEL`` names a path that
exists, any failure to load it fails the test: unloadable weights are exactly
the breakage an upgrade can cause.

Regenerate the fixture only when the model itself changes (which also needs a
migration, see ``schema_metadata``), never to make an upgrade pass:
``python -m tests.test_embedder_granite --write`` from ``embedder/``.
"""

import json
import os
import sys
from pathlib import Path

import numpy as np
import pytest

from tests.real_weights import call_with_real_model

FIXTURE = Path(__file__).parent / "fixtures" / "granite_r2_reference.json"
DEFAULT_MODEL = "ibm-granite/granite-embedding-311m-multilingual-r2"
EXPECTED_DIM = 768  # chunks.embedding is vector(768)
MIN_COSINE = 0.999

TEXTS = [
    "What is the notice period for terminating the lease?",
    "The tenant may terminate this lease by giving the landlord ninety days' written notice.",
    "Quel est le délai de préavis pour résilier le bail ?",
    "Le locataire peut résilier le bail moyennant un préavis écrit de trois mois adressé au bailleur.",
]


def _model_name() -> str:
    return os.environ.get("EMBED_MODEL", DEFAULT_MODEL)


def _cosines(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return (a * b).sum(axis=1) / (np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1))


def _embed_reference_texts(monkeypatch):
    """POST ``TEXTS`` to the service's ``/embed`` with the real model loaded by its lifespan."""
    import embedder.app as app_module

    monkeypatch.setattr(app_module, "NEEDS_PREFIX", False)
    return call_with_real_model(
        monkeypatch,
        app_module,
        _model_name(),
        lambda client: client.post("/embed", json={"texts": TEXTS, "task": "passage"}),
    )


@pytest.mark.requires_models
def test_granite_embeddings_match_reference(monkeypatch):
    reference = json.loads(FIXTURE.read_text())
    assert reference["texts"] == TEXTS, "fixture texts drifted from TEXTS; regenerate deliberately"
    r = _embed_reference_texts(monkeypatch)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["dimensions"] == EXPECTED_DIM == reference["dim"]
    got = np.asarray(body["embeddings"], dtype=np.float64)
    want = np.asarray(reference["vectors"], dtype=np.float64)
    assert got.shape == want.shape == (len(TEXTS), EXPECTED_DIM)
    # Cosine is blind to scale; the service promises unit vectors, as stored ones
    # are. Within 5e-3: the model computes in reduced precision, and its
    # normalized output measures 0.998-0.9995 on CPU and MPS, before and after.
    np.testing.assert_allclose(np.linalg.norm(got, axis=1), 1.0, atol=5e-3)
    cos = _cosines(got, want)
    assert cos.min() >= MIN_COSINE, (
        f"embeddings moved against {reference['generated_with']}: cosines {np.round(cos, 6).tolist()}"
    )


def _write_fixture() -> None:
    import sentence_transformers
    import torch
    import transformers
    from sentence_transformers import SentenceTransformer

    # CPU: the reference should not depend on which accelerator recorded it.
    model = SentenceTransformer(_model_name(), device="cpu")
    vectors = model.encode(TEXTS, normalize_embeddings=True)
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
                "dim": int(vectors.shape[1]),
                "texts": TEXTS,
                "vectors": [[round(float(x), 7) for x in row] for row in vectors],
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    print(f"wrote {FIXTURE}")


if __name__ == "__main__":
    if sys.argv[1:] != ["--write"]:
        raise SystemExit("usage: python -m tests.test_embedder_granite --write")
    _write_fixture()
