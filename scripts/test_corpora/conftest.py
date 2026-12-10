"""Shared configuration for the test-corpora sweep harness.

Imported by both the runner and the tests. Single source of truth for
constants like the API base URL and the model list. Override via env
vars or CLI flags in sweep.py.
"""

from __future__ import annotations

import os
from pathlib import Path

# Default targets the macOS native Harbor Clerk Server on its default api_port.
# Override via HC_API_BASE if you've changed the port (Preferences → API port)
# or if you're running Harbor Clerk via Docker Compose (use "https://localhost"
# and pass --ca-cert with Caddy's local root CA; --insecure is refused off loopback, #665).
API_BASE = os.environ.get("HC_API_BASE", "http://localhost:8100")
ANTHROPIC_API_KEY_ENV = "ANTHROPIC_API_KEY"

# The curated models, by Harbor Clerk model_id, read from the registry itself
# (src/harbor_clerk/llm/models.py) in its own order. This was a hand-kept copy: a model added to the
# registry was invisible to the sweep until someone remembered this file, and `--models` rejected it as
# unknown. Phase 4 sweeps over this list; the sweep skips, with a reason, the ones the instance has not
# downloaded or cannot fit. Phase 5 uses TOP_MODELS only.
from scripts.test_corpora.preflight import registry as _registry  # noqa: E402

ALL_MODELS = list(_registry())

# Two largest by parameter count. Used for Phases 5 and 6 parity comparison.
TOP_MODELS = ["qwen36-35b-a3b", "gemma4-26b-a4b"]

DEPTHS = ["light", "standard", "thorough"]
DEFAULT_DEPTH = "standard"
DEFAULT_TIME_LIMIT_SECONDS = 30 * 60  # 30 minutes
SAMPLE_EVERY_N = 5  # in-flight stdout sampling cadence

# The sweep's judge. Moved from claude-sonnet-4-6 on 2026-09-22 on price and vendor independence, after two
# bake-offs found no measurable quality difference between five candidates and this one at a fourteenth of the
# price of the incumbent (docs/reports/2026-09-21-judge-bakeoff.md, 2026-09-22-rubric-test.md). Scores from
# different judges are not comparable: change it on purpose, for a whole comparison. Must be priced in spend.yaml.
JUDGE_MODEL = "gpt-5.6-luna"
BASELINE_MODEL = "claude-sonnet-4-6"

WORKDIR_DEFAULT = Path("~/Library/Application Support/Harbor Clerk/test-corpora").expanduser()
RESULTS_DIR_NAME = "results"
