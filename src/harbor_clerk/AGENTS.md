# AGENTS.md — `src/harbor_clerk`

Backend invariants. Everything here is verified against source; stage
assignments, timeouts, and queue membership are published as a generated table
in `docs/architecture.md#ingestion-pipeline-stages`.

## Ingestion pipeline

- **Every stage is idempotent** and guarded by a row-level lock on
  `(doc_id, stage)` via `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Always call `mark_stage_done` on every exit path, including early returns.**
  An early `return` on a seq race once left a row `running` for 20 minutes; re-enqueue
  is suppressed while a row is `running`. It declines a cancelled (`error`) row. A cancel
  does not bump `pipeline_seq`: long loops poll `stage_run_is_current` per unit. It holds
  the worker's alarm off (`alarm_deferred`) until the pipeline advance has run.
- **A claimed run's writes check `stage_run_is_current` or its claim (`started_at`), never the seq alone.**
- **Sequential prefix:** `extract` → `ocr` → `chunk`. Then `entities` and
  `embed` fan out and **gate `finalize`**. `summarize` is a **background** stage
  on the `llm` queue and does not gate `finalize` (see `worker/pipeline.py`).
- An embed the embedder cannot serve (`EmbedderUnavailableError`) is requeued
  with a `retry_after` (`EMBED_RETRY_*`), not failed; a 4xx still fails (#619). One that gave up (`stage_gave_up`: `retry_exhausted`) is terminal until a reprocess: `advance_pipeline` re-enqueues nothing of that generation and keeps the document `error` (seq-guarded, #865). A transaction writing a document row and its job rows locks the document first, FOR NO KEY UPDATE, off the event loop (`DOC_BEFORE_JOB_LOCK_ORDER`, `pipeline.py`).
- **Three queues: `io`, `cpu`, `llm`.** A new stage must be assigned to one, and
  every queue must have a subscriber — a queue nobody listens to silently
  swallows work (`tests/test_docker_compose_queues.py` guards it).
- **OCR is conditional** and runs in-process (pypdfium2 + Tesseract), never Tika.

## Extraction

Three paths, not two. Plain-text formats decode directly via
`file_types.PLAIN_TEXT_EXTENSIONS`; markdown has its own branch preserving
heading structure (`worker/markdown_extract.py`); everything else goes through
Tika. Don't invent a fourth.

## Storage

All storage access goes through the `StorageBackend` ABC — never touch MinIO or
the filesystem directly. `STORAGE_BACKEND` selects the implementation (default `filesystem`). Uploads store
originals at `originals/docs/<doc_id>/<filename>` (staged under `tmp/uploads/`) and IMAP mail at `originals/<doc_id>/<filename>`,
both in the `originals` bucket; watched files have no stored copy.

Watched-folder documents are read in place from `source_path` and never written to; IMAP is the one case where content is fetched and stored (no file on disk). Read a document's bytes only through `watched_source` (`read_document_bytes`, `watched_state*`):
a document with any `WatchedFile` is watched, read in place only from an active one whose computed path its `source_path` is exactly. Never read an unverified `source_path` or a watched document's stored original; refuse `new_version` of a watched document (409).
Under Compose every reader of `source_path` (`app`, and the workers whose `QUEUE_STAGES` claim extract or OCR) mounts the watch directory read-only at the fixed `/data/watch`, the watcher too; `WATCH_ROOT` must be that directory or below it (#869, #871).
A new byte-reading stage goes in `BYTE_READING_STAGES` (`tests/test_docker_compose_watch_mount.py`). Watcher: gone files hide via `watcher/visibility.py` (with `/watch/remove`), moves keep the doc_id via `watcher/relocate.py` (with `/watch/rename`). **Events are hints:** act on what is on disk now (a move whose source is still there, or a create/modify whose path is gone, is judged by path), and nothing on the event path hard-deletes a row or document.
APFS ignores case: a file is present only when `watched_source.is_file_exact_case` (the one presence check; a dangling symlink or a directory is absent) agrees on every component (spelling read directly, `F_GETPATH` on macOS; a listing only as fallback, never cached: a FAT/exFAT root's stat never changes), and a sidecar is the file `with_suffix(".json")` opens on disk (`samefile`), not a name.
A reconcile removes nothing for a missing, unlistable or empty root (noise doesn't count; `unavailable_reason` says so: `root_*`, shown, never blocking; only discovery's `unmounted` makes a folder unusable, `folder_is_unavailable`),
nor under an unlistable dir or one with no entries at all (#868; logged only; a `.DS_Store` is an entry). A lost or replaced root's events are dropped (dev/ino).
Compose stores originals on the filesystem backend (`originals` volume), mounted rw where code writes, ro where it reads; never MinIO by default (#888, `tests/test_docker_compose_storage.py`).

## Retrieval

- Full-text search is **bilingual**: query `fts_en` and `fts_fr`, each through
  `search.websearch_tsquery`, which folds as the columns do (`fold_search_text`, #828).
- The reranker is on by default (`reranker_enabled`) and **degrades gracefully**
  — if it is unreachable, the merged FTS+vector score is the final ordering.
  Never let a reranker failure fail a search.
- Every result carries citations.

## Data model

- The `documents` model is **flat**. There is no version table; reprocessing
  updates the row in place. Same SHA on a known path is a no-op; a changed SHA
  reprocesses. A change of `status` into `deleted` moves `updated_at`, a hide (`removed`, reaped by `WatchedFile.removed_at`) or a restore does not (a `@validates` hook, #618; the purge reads it as the delete time); a bulk or raw-SQL `status` write must set it itself, and nothing may move a non-active row's `updated_at` backwards.
- `chunks.embedding` is `vector(768)` (Granite-R2). `schema_metadata` records
  the embedding model and dimension, and startup refuses a mismatch — changing
  the model requires a migration, not just a config edit.
- No `tenant_id`. Anywhere.

## The model registry states memory, and Swift mirrors it

Every `ModelInfo` in `llm/models.py` carries `kv_bytes_per_token` (and
`kv_fixed_bytes` for sliding-window or linear-attention layers), read from the
GGUF header and checked against the file by `tests/test_llm_models.py` when it
is downloaded. `memory_bytes`, `min_ram_gb` and `max_context` derive from them;
the API reports them, activation refuses a model whose weights alone do not fit
(no override: the launcher would refuse it too), and the macOS launcher clamps
`-c` to what fits or refuses to launch. `context_window` is what the app passes
as `-c`, so raising it is a memory change, not a documentation fix. Chat,
research and summarize budget prompts through `context_budget()`, never the
registry window: it is per request, `-c` divided by `-np`, because a slot
divides the context rather than adding memory (every model runs one slot).
A context is sized to leave a tenth of the Mac free (`FREE_MEMORY_DIVISOR`): the
headroom is what the host *uses*, and filling the rest gave the mini's 35B a
context Metal refused (#684). The margin never refuses a model; a tight fit runs
at `TIGHT_FIT_CONTEXT`. **A pinned context is a claim until the model has been
loaded at it.** The prompt cache (`--cache-ram`) gets what is left, up to 8 GiB:
margin, then context, then cache (`prompt_cache_mib`, `MemoryBudget.promptCacheMiB`). That bound is
safe only because the pin skips a state larger than the limit; a pin bump
re-reads `server_prompt_cache::alloc` (`PROMPT_CACHE_SEMANTICS_READ_AT`). Context
checkpoints (copies of a sliding-window cache or recurrent state, 32 per slot
by default) are bounded at `LLAMA_CTX_CHECKPOINTS` and budgeted:
`fixed_bytes(model)` is what every memory figure uses, never `kv_fixed_bytes`
alone. A new model states its `checkpoint_bytes`, in the registry and in Swift. The Swift mirror
(`Settings.swift`: filenames, slots, windows, `kvBytesPerToken`,
`kvFixedBytes`, `MemoryBudget`) is held to the registry by a test; a new model
needs all of them. `HC_GGUF_LIVE=1` checks headers from the Hub for models not
downloaded. **Docker Compose follows `LLM_MODEL_FILE`** (#654, gated on `config.is_compose()`): switching away from the served model, or deleting it, is refused; prompts are budgeted to `LLM_CONTEXT_TOKENS`; a summary waits at most 90 s per document. Details: [docs/architecture.md](../../docs/architecture.md#local-model-under-docker-compose).

## API keys over REST

The tier is enforced on both surfaces from one table, `REST_ROUTE_TOOLS`
(`api/scope.py`): each key-reachable REST route maps to the MCP tool whose data
it exposes, and `require_read_access` admits a key iff that tool is in its
effective set. A route using the dependency without an entry is closed to keys;
`tests/test_rest_api_key_tier.py` (add a `KEY_ROUTES` row) and `gen_docs` fail
on drift. Reads with no MCP counterpart (jobs, stats, watched folders, chat,
research) are `require_human_user`; there is no "any authenticated principal"
dependency, and `tests/test_gen_docs.py` refuses a blank gate unless public.
Keys never receive `source_path` / `watch_source_path`: wrap document-shaped
responses in `redact_paths_for_principal`; register a new path field in
`ABSOLUTE_PATH_FIELDS`, free text that may quote one (pipeline `error` text
does) in `ABSOLUTE_PATH_TEXT_FIELDS`. Snippet cap (#823): all chunk or page text
in a key-reachable payload goes through `passage_cap.py` (`cap_passage_text`,
`cap_text`, `snippet_cap`): each passage's first N characters (per passage, not
per document), never a window within it; null at 0; a stored negative is 0. Summaries
and metadata strings (not ISO dates) take the prefix and a size bound (`payload_bounds.py`); entities
drop offsets; `text_contains` matches in the prefix, longer `metadata_filter` strings are refused.
Ranked search still sees the whole document (#831). Row per surface: `tests/test_key_snippet_cap.py`.

## The chat token estimate is raw; the bounds are predicted

`llm/chat.py` estimates tokens by characters over `_CHARS_PER_TOKEN`, a prose
figure that runs at about half the tokenizer's count on tool results (#805).
Every bound (the context-budget stop, the history trim, the forced call's
outer deadline) compares against the next prompt as **predicted**
(`_predict_prompt_tokens`): the server's exact `usage.prompt_tokens` of the
last counted prompt, plus the messages appended since, weighted per message
(`_predict_messages_tokens`: tool results and their calls at the model's tool
ratio, prose and the schema at the prose ratio, as below); with no count yet,
the whole prompt weighted the same way. Reading prose at the tool ratio
trimmed a 16K history to 4 exchanges of 20 where the server takes 13; a
constant prose weight let a 1.8x (CJK) history be refused on every turn. Both
ratios have per-model tables for the life of the process (`_estimate_ratios`,
`_prose_ratios`). A refused first prompt is where a dense history is met: the
loop records the prose density from the refusal's count and retries the turn
once, trimmed against that count and the slot the refusal states; a refusal
once the turn has searched ends the search like the context budget, and the
forced call's retry shrinks the results (the history trim would keep the
latest tool row as the question); a first prompt refused twice is the error.
An increment under `_INCREMENT_FLOOR_TOKENS` raw tokens is not measured.
Prose is also kept per conversation (#810, `_conversation_prose_ratios`, in process,
replaced per measurement), read first; dropped at the start of a turn whose loaded history
holds a tool row; a searched turn reads the model's table; a prompt trimmed tool-less is measured.
The tool ratio is measured only as the **increment** between two counted prompts
of one turn's loop (the result and its call, nothing else): never from a
tool-less prompt, never from a turn's first prompt even when the history holds
results (diluted), never from the forced call (it drops the tools); blended at
half weight from the default, never replaced.
The prose ratio is measured over every prompt with no tool row, accepted or
refused (seed 1.2, replaced by the first measurement, blended after); once a
conversation has searched, its later first prompts are tool-bearing and
measure neither ratio. A count under
`_ESTIMATE_RATIO_MIN` times the estimate is distrusted, in the loop and in the
forced call. The one figure read bare, deliberately, is the per-result
truncation cap `tool_result_max_chars` (a retrieval-quality knob, not a
bound). llama-server (pin v0.4.1) sends usage only when the request carries
`stream_options: {"include_usage": true}`, in a last chunk whose `choices` is
an **empty array**: `chunk["choices"][0]` raises on it; read the last usage a
stream carries, once, after it. A new estimate-derived figure takes the
prediction or the weights; a new streamed call asks for usage, records it and
tolerates the empty-choices chunk (`research.py`'s streaming reader does not
ask for usage and still indexes `choices[0]`: asking without fixing the reader
crashes it). Orphan tool results 500 on gpt-oss: `_whole_tool_exchanges` (#839).

## Paths over MCP

The rule on both surfaces is the same, and keyed on one test: `principal.type
== "user"` is the signed-in human — a web-app request over REST, or the chat and
research tools, which run the `kb_*` functions in-process under
`Principal(type="user")` (`llm/tools.py`). The only other MCP principal types
are `api_key` and `oauth`, and both are external agents: they keep the MCP
contract of never receiving a path component (`tests/test_mcp_source_ref.py`),
while the human keeps the folder leaf in chat citations and the whole error text
in a tool chip, exactly as the web app shows them. The test describes the
credential, not the client: any JWT holder on the MCP port is the human, so a
harness that wants the agent view (the eval runner, a scripted client) must
authenticate with an API key — `answer_eval.py` warns when it falls back to a
login.

Concretely, in `mcp_server.py`: `_human_session()` is the predicate; every tool
loads its SourceRef context through `_source_context()`, which passes
`folder_label_from_path=_human_session()` to `load_source_ref_context` (never
call the loader directly from a tool); and pipeline error text goes through
`_error_text()` — `redact_path_tokens` from `api/scope.py` for an agent,
unchanged for the human (`kb_get_document` and `kb_ingest_status` today). The
REST search, find-all and passage routes pass `folder_label_from_path=
principal.type == "user"`, the test `documents.py` applies to `folder_name`.
`kb_get_document` reports a stage failure as `pipeline_error`, present only when
one failed: the chat tools read a top-level `error` key as "the call failed"
and render it verbatim with no citation (`llm/tools.py::summarize_tool_result`,
`llm/citations.py`), so no healthy payload may carry a key of that name.
Only unit tests reach the `[path]` branch (`test_mcp_source_ref.py`,
`test_rest_api_key_tier.py`); live D5 checks no stored error has a path (#851).

## Async gotchas

- `enqueue_stage()` uses a **sync** session. Calling it in a loop from an async
  endpoint blocks the event loop — wrap it in `run_in_executor`.
- SQLAlchemy enum members must be **lowercase** to match Postgres values: both
  `postgresql.ENUM` and `sa.Enum` send `.name`, not `.value`.
