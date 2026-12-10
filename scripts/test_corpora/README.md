# Harbor Clerk Test Corpora Sweep

Multi-hour test harness that exercises all 8 downloaded LLM models against
three structurally-different corpora (CUAD legal contracts, Enron email
subset, synthetic bilingual small-business). Six sequential phases, fully
restartable.

> **⚠️ Destructive.** This sweep wipes the Harbor Clerk instance's documents,
> watch folders, and storage objects between every corpus ingest. Use a
> dedicated HC instance — never run it against one that holds documents you
> care about. See [RUNBOOK.md](RUNBOOK.md#%EF%B8%8F--this-sweep-is-destructive) for the full impact list.

See [`docs/superpowers/specs/2026-05-04-test-corpora-execution-design.md`](../../docs/superpowers/specs/2026-05-04-test-corpora-execution-design.md) for the full design.

## Quickstart

Prerequisite: Harbor Clerk is running locally as the macOS Server menubar app. A `docker compose up` instance is not supported by the sweep's ingest flow: the sweep registers the corpus folder with `POST /api/watch/folders`, which answers 409 on Docker (folders are discovered under `WATCH_ROOT`), and the corpus directory is not mounted into the containers. The Docker row below is kept for reference until the sweep supports discovery-based ingest.

| Setup              | URL                                                             | TLS?                    |
| ------------------ | --------------------------------------------------------------- | ----------------------- |
| **macOS native**   | `http://localhost:8100` (default; check Preferences if changed) | no                      |
| **Docker Compose** | `https://localhost:443` (Caddy's local CA)                      | yes — pass `--ca-cert`  |

The harness has its own `pyproject.toml` and venv (separate from Harbor
Clerk's main venv, since it needs different deps — `anthropic`, `mcp`,
`tenacity`, `pypdfium2`, etc.). Use `uv --project scripts/test_corpora` so
uv picks the harness venv but the cwd stays at the repo root (so the
`scripts.test_corpora.runner.sweep` module path resolves):

```bash
export ANTHROPIC_API_KEY="sk-ant-..."   # the baselines (a claude-* --baseline-model; a gpt-* one needs OPENAI_API_KEY)
export OPENAI_API_KEY="sk-proj-..."     # the judge (gpt-5.6-luna); a run without a judged phase does not need it
export HC_USERNAME="admin@example.com"
export HC_PASSWORD="..."
export HC_API_BASE="http://localhost:8100"   # or "https://localhost" for Docker
export HC_EVAL_DISPOSABLE=1                  # this run WIPES the instance; see "The instance is wiped" below
cd /path/to/mcp-gateway
uv --project scripts/test_corpora run python -m scripts.test_corpora.runner.sweep \
    --run-id 2026-05-05-full \
    --workdir ~/Library/Application\ Support/Harbor\ Clerk/test-corpora
    # on Docker Compose add --ca-cert ./caddy-root.crt (see "TLS" below)
```

First-time setup (one-time per fresh harness venv):

```bash
cd /path/to/mcp-gateway/scripts/test_corpora
uv sync --extra test
uv run python -m spacy download en_core_web_sm   # for entity_overlap metric
```

The harness will log in with `HC_USERNAME` / `HC_PASSWORD` (must be an admin
account — Phase 4+ calls `delete_all_documents` between corpora). If those
env vars are missing, only `--phases 0` and `--dry-run` will succeed.

## Scope a run with --corpora / --phases

`--corpora` filters to a subset of corpora (comma-separated):

```bash
# Phase 0 acquisition for CUAD only — skips the synthetic generation that
# would cost ~$3-5 in Anthropic API spend
uv --project scripts/test_corpora run python -m scripts.test_corpora.runner.sweep \
    --run-id smoke-$(date +%s) --phases 0 --corpora cuad
```

`--phases` filters to a subset of phases (range or comma list): `--phases 0`,
`--phases 0-2`, `--phases 1,4,5`.

## The instance is wiped

Before each corpus the sweep deletes **every watched folder and every document** on the instance, so that
each corpus is measured alone (the delete takes uploads and fetched mail with it). Pointed at the wrong
instance, that destroys a working index. It refuses to start (exit code 4) unless all of these hold:

- `HC_EVAL_DISPOSABLE=1` is set. Set it only for an instance whose documents you can lose.
- `--api-base` is loopback. Nothing remote is ever wiped.
- Every watched folder on the instance is one of this harness's ingest directories
  (`<workdir>/<corpus>/ingest`). A folder of your own is the sign of a real corpus, whatever the environment
  says.

- It has no connected mailbox. Fetched mail is stored, not read in place, and cannot be re-read.
- If it holds documents, one of the harness's folders is there to account for them. Documents with no
  harness folder are someone's uploads.

What the guard cannot see, so look yourself before you set the flag: uploads made to an instance that also
holds a harness corpus; mail documents whose account has since been removed (the documents stay, the
mailbox check sees no account); and a loopback address that is an SSH forward to a machine somewhere else.

The flag and the address are checked before anything is written, and a run that this refusal created is
taken back, so the same command works once the instance is right: no `--resume`. Only what that invocation
made is removed: a run that already existed stays (with any `--rerun`/`--skip` flips you passed, which are
saved before the instance is looked at), and so does a ledger that was already there. If the instance changes under a running sweep, the check beside the deletion ends
the run with the same code. `--no-ingest`, `--dry-run` and phases that ingest nothing (0, 2, 3) wipe nothing
and need no flag.

## Which models run

Every model in the registry (`src/harbor_clerk/llm/models.py`, read directly: there is no second list to
update), or the ones named with `--models`. Models the instance has not downloaded, or cannot fit in memory,
are skipped with a reason before the run, and every start reconsiders what an earlier one skipped: download
the model, `--resume`, and its units run. "Cannot fit" means the app would refuse to load it at any context;
a model whose full window does not fit still runs, clamped. The spend estimate is made before this (it
needs no login), so it prices the skipped models too: it errs high.

## Is the machine fit to measure on?

```bash
uv --project scripts/test_corpora run python -m scripts.test_corpora.preflight --models qwen3-8b,qwen35-9b \
    --json "$WORKDIR/results/$RUN/preflight.json"
```

Thermal pressure, power, free memory, a busy GPU at idle, other model servers, the installed `llama-server`
against the pin, the spaCy model `en_core_web_sm` (the `entity_overlap` metric loads it on the first local-model
answer, and a fresh venv does not have it; the check names the install command and fails whatever phases the run
will do, since the preflight does not know them, #683), whether each model fits
this machine (a named model that cannot load fails; with no `--models`, it only warns, since the sweep skips it),
and the health of the instance `HC_API_BASE` names (its certificate checked as the sweep checks it: pass the
same `--ca-cert`, or `--insecure` on loopback only). A check that
could not look (no app bundle, not a Mac) makes the verdict `warn`, never `pass`. It changes nothing. Exit 1
means a number taken now is not a baseline; the report carries the verdict either way. It exists because a
Mac mini sat at thermal pressure "Sleeping", its GPU held at the lowest clock step, through weeks of
measurements, and `pmset -g therm` recorded nothing (#652).

## The report

```bash
uv --project scripts/test_corpora run python -m scripts.test_corpora.report \
    --run-dir "$WORKDIR/results/$RUN" --out docs/reports/
```

One dated file per run, never overwritten: the run, the commit and machine that ran it (recorded when it
started, not when the report is rendered), corpora, judge, spend, the preflight verdict, a row per corpus and
model with what was planned beside what ran, the models this machine did not run and why, spend by call
kind, and a Reading left for whoever ran it. The `benchmark` skill (`.claude/skills/benchmark/SKILL.md`) is the whole loop.

## Cloud spend is capped

Every cloud call the harness makes (baselines, judges, the cross-judge, synthetic-corpus generation) goes
through `runner/spend.py`, and a run cannot spend more than `cap_usd` in [`spend.yaml`](spend.yaml): USD 35
since 2026-10-14, 25 before (ADR 0001, decision 6, amended).

- **Before the run**, the pending units are priced from the per-kind token estimates in `spend.yaml`. A run
  estimated over the cap does not start (exit code 3); narrow it with `--phases`, `--corpora`, `--models` or
  `--no-judge`.
- **The baselines are most of the money.** A baseline question is a tool loop that re-sends its whole
  transcript on every call. Measured on CUAD: 376,000 input tokens and USD 1.18 a question without caching, and
  one question that took 24 calls cost USD 5.98 (#682). The loop is bounded at `MAX_MODEL_CALLS` (16; the last
  call is made with tools off and told to answer, the baseline records `stopped_by: model_call_limit`, and the
  report names it),
  and every call carries prompt-cache breakpoints. The estimate is the split measured on the dearest cloud-subject
  run so far, Claude Fable 5.1 on the 20 keyed CUAD questions on 2026-10-15 (per question 52 K tokens written to
  the cache, 219 K read, 1.6 K out, 4.3 calls, in Sonnet-4.6 tokens), priced at each model's own cache rates and
  scaled by its tokenizer (`spend.yaml`), plus, on a model whose thinking is always on (Claude 4.7 and later,
  GPT-6), the thinking a call measured on the same runs (250 for the Claude rows, 25 for GPT-6) billed as output
  and carried in the cache: Sonnet 4.6 USD 5.7, Opus 5.5 USD 9, Fable 5.1 USD 22, gpt-6-astra USD 19 for the 20
  (Fable cost 21.46 and astra 20.66). Enron costs more a question than CUAD; the synthetic corpus cost the same
  or less on the frontier runs. **One corpus per run**; the per-call reservation (next bullet) is what needs the
  headroom. Correct the row from a run's `spend.json` as the comment in `spend.yaml` says.
- **A reservation is refused before a call, not after.** Before every call the meter reserves its worst case (the
  whole transcript at the hour-write rate plus `max_tokens` at the output price: about USD 5.6 for a late Fable
  5.1 call with a 150K-token transcript), and a reservation that would cross the cap is refused. So a run whose
  estimate sits within one such reservation of the cap is expected to stop with exit 3 before its last question,
  finished units saved (at the old 25.00 cap, Fable's 24.11 estimate would have ended around question 17). Rule of
  thumb: the estimate plus the largest single-call reservation must fit under the cap for the run to finish.
- **The meter prices what the vendor bills.** An Anthropic cache write by its lifetime (the five-minute rate the
  loop asks for, from `usage.cache_creation`; the hour rate when a response does not say), a cache read at the
  read rate; an OpenAI cached prefix (`usage.*_tokens_details.cached_tokens`) at the cached rate and a cache write
  at 1.25x, the rest at input. Before 2026-10-14 every Anthropic write was priced as an hour (1.6x) and every
  OpenAI prompt token as uncached input (about 3x on a tool loop). `spend.json` and the report's Cloud spend table
  show the writes by lifetime and the cached and uncached tokens apart.
- **`--baseline-model` names the cloud model that answers phase 1** (default `claude-sonnet-4-6`; must be priced
  in `spend.yaml`). It is the reference phase 4 is scored against, and, on a keyed corpus, the *cloud subject*
  the report scores against the answer key in its own table (model, questions, calls, answers stopped at the
  call limit, the key mean and per-kind means, USD). A run keeps its baseline model: a resume with another is
  refused, as a second judge is. One model per run and one corpus per run; a GPT-6 model takes its tools through
  OpenAI's Responses API (`runner/providers/openai_provider.py`) and needs `OPENAI_API_KEY`.
- **Before each call**, its worst case (request size plus `max_tokens`, at the cache-write price when the
  request carries cache breakpoints) is reserved against the running
  total. A call that could cross the cap is not made, and the run stops with exit code 3 (the sweep,
  `--mode answer-eval`, the audit's `--cross-judge` and `rerun_pr_j` alike). Finished units are saved, and
  `--resume` continues the same run against the same ledger (a run whose ledger names another judge is
  refused unless `--judge-model` names that judge: a resume never mixes two judges' scores). The unit that was about to be judged when the
  cap hit keeps its metrics row with empty verdict columns. There is no judge-only pass yet (#663): `--rerun`
  would judge it, but only by redoing its local compute. A run that has reached its cap can be resumed with
  `--no-judge` (the ledger keeps the judge it already used); judging the rest is a new `--run-id`, with its
  own cap.
- **A refused setting is exit code 3 too**: a cap above `spend.yaml`'s, a cap that is not a number, a second
  judge on a resumed run.
- **A call that fails** costs nothing where the request is known not to have been served: the API answered
  with an error status, the connection was never made, or the SDK rejected the request before sending it (no
  credentials). A read timeout, a connection dropped mid-request or an interrupt may have been served and
  billed, so it is charged its worst case and counted under `estimated_calls`.
- **Retries are metered.** The SDK clients are built with `max_retries=0` and the meter retries what they
  would have (connection errors, 408, 409, 429, 5xx, and whatever `x-should-retry` says; two more attempts,
  waiting the server's `Retry-After` when it is a minute or less), so every attempt is in the ledger.
- In `--mode retrieval-eval`, exit code 3 already means "prior label not found". That mode makes no cloud
  calls, so the two meanings never meet.
- **answer-eval's verdict cache** is keyed by corpus and model, not by judge, so each verdict records the judge
  that made it. A verdict from another judge is re-judged, never reused under this one's name.
- **After each call**, `<run_dir>/spend.json` is rewritten with the total, the calls, and tokens and dollars
  per model and per call kind. A dated report quotes its spend and its judge from there.
- `--spend-cap-usd N` (or `HC_EVAL_SPEND_CAP_USD`) lowers the cap for one run. Raising it is an edit to
  `spend.yaml`, in a PR.
- A model with no price in `spend.yaml` cannot be called. Add the list price and the date you read it.
- `--questions-dir DIR` asks the questions in `DIR/<corpus>.yaml` instead of `questions/`; `questions/keyed/`
  has CUAD and synthetic questions with an answer key (`<corpus>.key.json`), and every answer to a keyed question
  is also scored against it in `metrics.csv` (`answer_key_score`, 0 to 1, from the answer's text; a document id
  written in the text names that document, resolved through the citations the answer's tools returned) and the
  report ("answer key (0-1)"). The synthetic key is tied to the corpus generation it was counted over (its
  `_generation` header; `corpora/synthetic_key.py` regenerates it): a run that would score it against another
  generation, or against no corpus, refuses to start, so acquire the synthetic corpus with a run on the standard
  questions first (no `--questions-dir`; `--phases 0` is enough), then regenerate the key from it. A run is its
  questions: the ledger records the directory, a resume must name the same one (a run from before the synthetic
  key holds synthetic units under the standard ids and is refused under `questions/keyed`), and a keyed run's
  judge columns are not comparable with a standard run's.
- `--judge-model` changes the judge. The default is `gpt-5.6-luna` (since 2026-09-22, on price and vendor
  independence: `docs/reports/2026-09-22-rubric-test.md`), so the default run needs `OPENAI_API_KEY` as well as
  `ANTHROPIC_API_KEY` for the baselines; a Claude judge works too. Scores from different judges are not
  comparable: change it for a whole comparison, never halfway through one.

**First-run gotchas for a cloud subject.** Claude Fable 5.1 requires 30-day data retention on the organization
and returns 400 otherwise: check the Console before a run, because the sweep wipes the instance and ingests the
corpus before the first baseline call can fail. A `gpt-*` subject needs `OPENAI_API_KEY`, not the Anthropic key.
A thinking model's first run is the one that corrects the provisional thinking figure: read `spend.json` after it.

**One cap per process and ledger.** The sweep reads its ledger under the run's lock. The modes that take no
lock, and a run split across two machines (RUNBOOK: phase 4), each count from their own ledger, so a split
run's cap is per machine: lower each with `--spend-cap-usd`, and see `runbooks/parallel-twins.md` for bringing
the second machine's ledger back, without which the run's recorded spend under-reports.

The estimates in `spend.yaml` are provisional until a metered run is on record. Correct them from
`spend.json`'s `by_kind`: tokens divided by **`units`**, not by `calls`. The estimates are per unit of work,
and a baseline question is a tool loop of several calls; dividing by calls would shrink that estimate by
the loop's length and weaken the refusal.

## Resume after interrupt

```bash
uv run python -m scripts.test_corpora.runner.sweep \
    --run-id 2026-05-05-full --resume
```

## Force re-run a slice

```bash
uv run python -m scripts.test_corpora.runner.sweep \
    --run-id 2026-05-05-full --rerun "phase=5,model=qwen36-35b-a3b,corpus=cuad"
```

## Output layout

`<workdir>/results/<run-id>/`:

| Path                                                     | What                                                          |
| -------------------------------------------------------- | ------------------------------------------------------------- |
| `state.json`                                             | resumable state — every (phase, corpus, model, q, depth) cell |
| `spend.json`                                             | cloud spend so far: cap, total, calls, tokens and USD per model and per call kind, judge and baseline model |
| `baselines/<corpus>/<question_id>.json`                  | the cloud baseline (`--baseline-model`, default Sonnet 4.6); the file names its model |
| `responses/<corpus>/<model>/<question_id>__<depth>.json` | local-model response                                          |
| `judge/<corpus>/<model>/<question_id>__<depth>.json`     | Phase-5 judge verdict                                         |
| `metrics.csv`                                            | one row per completion                                        |
| `log.txt`                                                | full run log                                                  |

## Verifier validation runs

Harbor Clerk's citation verifier is off by default. To validate it as a
display-only grounding signal, enable verifier emission without enabling the
revision pass, then run a focused Research sweep:

```bash
jq '.research_verifier_enabled = true | .research_verifier_revision_enabled = false' \
    "$HOME/Library/Application Support/Harbor Clerk/config.json" > /tmp/hc-config.json
mv /tmp/hc-config.json "$HOME/Library/Application Support/Harbor Clerk/config.json"

uv --project scripts/test_corpora run python -m scripts.test_corpora.runner.sweep \
    --run-id verifier-smoke-$(date +%Y%m%d-%H%M) \
    --workdir ~/Library/Application\ Support/Harbor\ Clerk/test-corpora \
    --phases 4 --models qwen36-35b-a3b --corpora cuad
```

Research response artifacts preserve per-citation SSE verdicts under
`result.verifier_verdicts`. `metrics.csv` also includes aggregate
`verifier_total`, `verifier_supported`, `verifier_partial`,
`verifier_unsupported`, and `verifier_skipped` columns. Use those aggregates
only as validation data for a "citation support" or "grounding check" UI; do
not present them as answer-correctness percentages.

Generate a report from the verifier columns:

```bash
uv --project scripts/test_corpora run python -m scripts.test_corpora.runner.verifier_report \
    --run-dir "$HOME/Library/Application Support/Harbor Clerk/test-corpora/results/verifier-smoke-YYYYMMDD-HHMM" \
    --output verifier-report.md \
    --json-output verifier-report.json
```

The report labels the run `candidate`, `review-required`, or
`insufficient-data`. Treat `candidate` as permission to spot-check examples
before a UI default-on decision, not as an automatic product verdict. Treat
`review-required` as a prompt to inspect examples and decide whether the
answers were weak, the citations were thin, or the verifier itself was noisy.

## Troubleshooting

- **API unreachable:** check `curl "$HC_API_BASE/api/system/health"`. The default `HC_API_BASE` is `https://localhost` (Docker); on macOS native, set it to `http://localhost:8100` (or whatever port your Harbor Clerk Server is configured for).
- **State file locked:** another runner is using it; check `state.lock`. After a hard crash, delete the lock file manually after confirming no `python -m scripts.test_corpora.runner.sweep` process is running.
- **DB pool exhausted under sweep load:** see `docs/debugging.md`
- **`401 Unauthorized` on Phase 1+:** `HC_USERNAME` / `HC_PASSWORD` aren't set or the account isn't admin. Phase 4 needs admin (it calls `/system/delete-all-documents`).
- **`409 Conflict` on `start_research`:** another research task is already running on that Harbor Clerk instance. Wait for it to finish or stop it via the UI.

## First-run gotchas

These are known footguns surfaced during the build-out:

- **CUAD release URL.** The current `CUAD_RELEASE_URL` in `corpora/cuad.py` points at a Zenodo `.zip` but `_extract` opens it with `tarfile`. If the real download is a ZIP, `_extract` will fail. Fix by switching to `zipfile` or finding a tar.gz mirror. Not exercised by the unit test (which uses a synthetic tar.gz fixture).
- **Enron HuggingFace dataset.** `corbt/enron-emails` may not exist or may have a different layout. Alternates: `snoop2head/enron_aeslc_emails`. Edit `_download_corpus` in `corpora/enron.py` if the real download fails.
- **Synthetic generation cost.** Default produces ~280 documents via Sonnet 4.6, costing roughly $3-5 in API spend. Run a small subset first (e.g. `synthetic.acquire(workdir, doc_counts={"invoice": 5}, ocr_subset_count=0)`) to spot-check tone and structure before committing to the full set.
- **spaCy entity-overlap test.** `test_entity_overlap_english` requires `en_core_web_sm` to be installed in whichever venv pytest uses. If it fails with `ModuleNotFoundError`, install the model: `uv run python -m spacy download en_core_web_sm`. Harbor Clerk's main venv already has it; the harness's own venv may not.
- **TLS.** Docker Compose's Caddy signs its certificate with its own local root CA. Copy that root out of the `caddy_data` volume and verify against it: `docker compose cp gateway:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt`, then pass `--ca-cert ./caddy-root.crt`. The CA is added to the default trust, not used instead of it, and it governs the MCP sessions as well as the REST client. `--insecure` skips verification altogether and is refused unless `--api-base` is a loopback host (`localhost`, `127.0.0.1`, `::1`); against any other host it would hand the login and the corpus to whoever is on the path (#665). On loopback it wins over `--ca-cert`, which is then ignored with a note. The macOS native app serves plain HTTP on `localhost:<api_port>`, so neither flag applies there.
- **Model-switch warmup.** Each `activate_model()` triggers llama-server to (re)load weights. For a 22 GB model this takes 30-60 s before queries can succeed. The harness's `wait_for_model_ready` polls until ready, but the first cell of a new model still pays this cost.

## Running the test suite

```bash
cd /path/to/mcp-gateway/scripts/test_corpora
uv run pytest -v
```

All harness modules are unit-tested with `httpx.MockTransport` for the Harbor Clerk client and `MagicMock` for the Anthropic client — no network or API spend during tests.
