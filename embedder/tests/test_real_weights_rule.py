"""The skip-or-fail rule of the real-weight regression checks, without weights.

Each check's model load is made to raise the OSError sentence-transformers
raises for a folder with no model file. Not marked ``requires_models``: these
run in CI, so a check that turns a broken local model into a skip cannot land.
"""

# Imported before any test sets EMBED_MODEL / RERANKER_MODEL: each module reads its
# variable once at import, and a first import under a test's temp path would leak
# that path into every later test's MODEL_NAME.
import embedder.app  # noqa: F401
import embedder.reranker  # noqa: F401
import pytest

from tests.test_embedder_granite import _embed_reference_texts
from tests.test_reranker_regression import _rerank_reference_cases

_NO_WEIGHTS = OSError("Error no file named model.safetensors found in directory")


def _failing_load(*_args, **_kwargs):
    raise _NO_WEIGHTS


# (env var the check reads, the class its service loads, the check's call)
CHECKS = {
    "granite": ("EMBED_MODEL", "embedder.app.SentenceTransformer", _embed_reference_texts),
    "reranker": ("RERANKER_MODEL", "embedder.reranker.CrossEncoder", _rerank_reference_cases),
}


@pytest.mark.parametrize("check", sorted(CHECKS))
def test_a_load_error_on_an_existing_local_path_fails(monkeypatch, tmp_path, check):
    env_var, loader, call = CHECKS[check]
    (tmp_path / "config.json").write_text("{}")
    monkeypatch.setenv(env_var, str(tmp_path))
    monkeypatch.setattr(loader, _failing_load)
    with pytest.raises(OSError, match="model.safetensors"):
        try:
            call(monkeypatch)
        except pytest.skip.Exception as skip:
            # A skip would escape pytest.raises and mark this test skipped, not failed.
            pytest.fail(f"a load error on an existing local path was skipped: {skip}")


@pytest.mark.parametrize("configured", [None, "missing-dir"])
@pytest.mark.parametrize("check", sorted(CHECKS))
def test_absent_weights_skip(monkeypatch, tmp_path, check, configured):
    env_var, loader, call = CHECKS[check]
    if configured is None:
        monkeypatch.delenv(env_var, raising=False)
    else:
        monkeypatch.setenv(env_var, str(tmp_path / configured))
    monkeypatch.setattr(loader, _failing_load)
    with pytest.raises(pytest.skip.Exception, match="weights not available"):
        call(monkeypatch)
