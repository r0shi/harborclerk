"""The container healthchecks import httpx from this venv.

docker/reranker.Dockerfile's HEALTHCHECK and the embedder and reranker
healthchecks in docker-compose.yml run ``python -c "import httpx; ..."``, and
CI's container-scan job imports it in both images. The service code never
imports it, so nothing else notices when it leaves the lock: it used to arrive
through huggingface-hub 1.x, and 2.x replaced it with httpx2. Without it every
healthcheck fails and Compose never marks the services healthy.
"""

import importlib.util
import re
import tomllib
from pathlib import Path


def test_httpx_is_installed():
    assert importlib.util.find_spec("httpx") is not None


def test_httpx_is_a_declared_dependency():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    names = {re.split(r"[\s<>=!~\[;]", dep, maxsplit=1)[0].lower() for dep in project["dependencies"]}
    assert "httpx" in names
