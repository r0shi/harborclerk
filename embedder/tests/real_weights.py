"""The skip-or-fail rule for the opt-in regression checks that load real weights.

A check skips only when the weights are absent: the model's environment variable
names no existing path, and the Hub id is neither cached nor downloadable (the
library raises ``OSError`` when offline, ``HF_HUB_OFFLINE=1`` or no network;
online, it downloads the weights and the check runs). When the variable names a
path that exists, any failure to load it fails the check: weights that no longer
load are exactly the breakage a dependency upgrade can cause.
"""

from collections.abc import Callable
from pathlib import Path

import pytest


def names_local_weights(model_name: str) -> bool:
    """Whether ``model_name`` is a path that exists, i.e. weights the caller says are there."""
    return Path(model_name).exists()


def call_with_real_model(monkeypatch, app_module, model_name: str, request: Callable):
    """Run ``request(client)`` against ``app_module.app`` with its lifespan loading ``model_name``.

    Returns what ``request`` returns. Skips when the weights are absent (see the
    module docstring); a load error on an existing local path propagates.
    """
    from fastapi.testclient import TestClient

    monkeypatch.setattr(app_module, "MODEL_NAME", model_name)
    try:
        with TestClient(app_module.app) as client:
            return request(client)
    except OSError as exc:
        if names_local_weights(model_name):
            raise
        pytest.skip(f"model weights not available ({model_name}): {exc}")
