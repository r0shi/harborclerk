# Harbor Clerk Integrations

Harbor Clerk can expose a local document archive to external models and local
agent harnesses through two surfaces:

- **MCP** for cloud models and connector-style clients that can call structured
  tools over HTTPS.
- **CLI** for shell-first local agents such as Codex, Claude Code, OpenClaw,
  and Aider.

Both surfaces use the same scoped API key model, audit logging, citations, and
tool contracts. Use MCP when a client speaks MCP natively. Use the CLI when an
agent is better at composing shell commands than remote tool calls.

## Data Boundary

Harbor Clerk does not upload the full corpus to connected tools. External MCP
clients receive only tool responses: retrieved snippets, citations, document
titles, folder labels, relative paths, and structured metadata needed for the
request. Cloud model providers may see that response content and the tool
arguments they are asked to run.

CLI usage stays on the local machine unless the agent harness itself sends
command output to a cloud model. Treat local agent harnesses as capable
operators: give them scoped keys, rate limits, and expiry dates just as you
would for a cloud connector.

By default, agent-visible paths should avoid absolute local filesystem paths.
Use relative paths and folder aliases unless a local-only workflow explicitly
needs more detail.

Cloud access through MCP is the supported release path for external models.
Direct provider-backed Ask/Research inside the Harbor Clerk app is a separate
fast-follow surface and should ship only after citation preservation, provider
key storage, disclosure, path policy, and failure-mode tests are stable. See
[Cloud model boundaries](cloud-model-boundaries.md) for the release gate.

## API Key Guidance

Create a dedicated API key for each external tool or harness.

- **Search**: search and enumerate documents.
- **Read**: search plus passage reads, document metadata, outlines, identifier
  verification, and date lookup.
- **Full**: all read-only tools, including full document reads, entity tools,
  related-document tools, and ingest-status checks.

Recommended defaults:

- Cloud connector: **Read**, folder-scoped when possible, snippet caps enabled.
- Local agent harness: **Read** for normal citation workflows; **Full** only
  when the agent needs full-document reads, entity tools, or ingest-status
  checks.
- Autonomous agent: rate limit and expire the key. Review usage in the audit
  dashboard.

The admin-only tools `kb_system_health` and `kb_reprocess` are never available
to API keys.

### Tiers apply over REST too

The same key authenticates REST calls under `/api`, and the same tier governs
them. Each REST route an API key may reach is mapped to the MCP tool whose data
it exposes (`REST_ROUTE_TOOLS` in `src/harbor_clerk/api/scope.py`): a key may
call the route iff it may call the tool, so a per-key tool override moves both
surfaces together and the tool checklist in **Settings -> API Keys** describes
REST as well as MCP. The generated [REST API table](architecture.md#rest-api)
labels every such route `key ≥ tier (tool)`; every other REST route — jobs,
stats, watched folders, chat — has no MCP counterpart and refuses API keys.

API keys never receive absolute on-disk paths (`source_path`,
`watch_source_path`) from REST, at any tier. Only the web app's own sessions do.

### Snippet caps

A key's snippet cap (**Max snippet chars** in **Settings -> API Keys**) bounds
the passage and page text the key receives, on every surface: MCP search hits
(`kb_search`, `kb_batch_search`, at every `detail` level), `kb_find_all`
snippets and top chunks, `kb_read_passages` (and its context),
`kb_expand_context`, `kb_read_document`, the CLI (which speaks MCP), and the REST
equivalents (`POST /api/search`, `/api/search/find-all`, `/api/passages/read`,
`GET /api/docs/{id}/content`). Under a cap of N, a passage is the chunk's (or
page's) first N characters, never a window positioned on a search term or an
offset within it; a brief trim may add a trailing ellipsis. The cap is per
passage, not per document: a caller chooses which chunks and pages to read, so it
can receive the first N characters of each. `kb_read_document` and `/content`
return the first N characters of the requested range in all, and `/download` (the original's bytes)
is refused to a key with a cap. A cap of 0 returns citations and metadata with
the text fields null or absent. Leave the cap unset for no limit; negative values
are rejected.

The cap bounds the text a key receives, and the filters that answer yes or no
about text answer only about what the key can see (#831):

- Summaries (`kb_get_document`, `kb_list_recent`, `kb_corpus_overview`,
  `kb_find_related` and `GET /api/docs`, `/api/docs/overview`, `/api/docs/{id}`,
  `/api/docs/{id}/related`) and every metadata string value (`kb_get_document`'s
  `metadata`, the search `discriminator_hint`, `kb_verify_identifier`'s
  `discriminating_fields`) are their first N characters, null at 0.
- A `text_contains` filter (`kb_search`, `kb_find_all`, `POST /api/search`,
  `/api/search/find-all`) matches only within each chunk's first N characters.
  The MCP tools say so in a `text_contains_scope` note; the REST search routes
  apply the same restriction without a note, so an empty REST result under a
  cap may mean the literal lies past the cap.
- A `metadata_filter` is an exact match on the whole stored value, so a string
  value longer than N is refused (422 over REST, an `error` result over MCP) on
  `kb_search`, `kb_batch_search`, `kb_find_all`, `kb_documents_by_date`,
  `POST /api/search` and `/api/search/find-all`, and at a cap of 0 every string
  filter is, and a null filter value too (every string shows as null at 0),
  except a strict ISO date on a date field (see Dates below). Every `email.*`
  filter is accepted at any cap and length (see Mail headers below).
- `kb_verify_identifier` matches `tika.title` and metadata identifier fields only
  against stored values within N (document titles and filenames still match).
  It, and the search `discriminator_hint`, compare metadata values as the key
  sees them; the hint suggests a filter only for values shown whole.
- `kb_entity_search` returns entity strings without their `start_char` /
  `end_char`.

What the cap does not bound:

- **Ranked search.** The `query` of `kb_search`, `kb_batch_search`, `kb_find_all`,
  `kb_documents_by_date` and the REST search routes is matched against the whole
  document, as ranking must be. Which documents come back, and a quoted phrase
  query in particular, can indicate that words occur past the cap.
- **Dates.** A strict ISO 8601 date or datetime sitting directly in
  `tika.created_at`, `frontmatter.date` or `sidecar.date` (the value itself, or
  an element of a list there) is structured data. The strict form is
  `YYYY-MM-DD`, optionally followed by `T` or a space and `HH:MM`, `:SS`, up to
  six fractional digits, and `Z` or `±HH:MM`. Under a cap,
  `kb_get_document` returns such a date whole and a `metadata_filter` may name it
  whatever its length, list elements included. `kb_documents_by_date` sorts,
  filters (`after`, `before`, `date_field`) and reports only on a scalar date at
  that path (never a list) and, under a cap, on nothing looser. Anything
  else stored under those keys, such as `2024-01-15 08:00:00 PST` or a value
  nested in a dict, is text: it is capped, refused as a filter past the cap, and
  ignored by the date tool for a capped key. Uncapped callers keep the date
  tool's wider reading, which takes any value that starts `YYYY-MM-DD`.
- **Mail headers.** The sender, recipients, cc, subject, message and thread ids
  and date of a message are envelope fields, like a title, stored in their own
  columns: they are outside the snippet cap, and every `email.*` filter is
  accepted for every key. The same holds for the headers Tika stored in
  metadata for older messages (`tika.email_from`, `email_to`, `email_cc`,
  `email_subject`, `email_date`), which citations fall back to: shown whole in
  `kb_get_document` and accepted as filters under any cap. The header block at
  the start of a message's first passage is passage text, and is capped like
  the rest of it. Any surface that returns these fields to a key bounds them by
  the RFC limits: an address at most 254 characters (RFC 5321), a message id,
  subject or display name at most 998 (RFC 5322's line limit), and a To or Cc
  list at most 10 addresses plus a count. Today a citation carries the display
  sender (a name, bounded at 998, or an address, at 254) and the subject (998).
- **Pipeline state.** Under any cap a key may learn that a summary exists (the
  `summary_state` filter, `summary_model` and `summarize_job_status` on
  `/api/docs`, the summarize stage in job lists): that is processing status. It
  never receives a summary's text past the cap. A null `metadata_filter` is still
  refused at a cap of 0, because whether a metadata field holds hidden text is
  content.
- Document titles, headings, and entity strings.

Independently of any cap, every MCP tool result (and every REST response to a
key) bounds summaries at 1,500 characters, each metadata string at 1,000 and a
metadata payload at 4,000 characters of JSON. Each item is sized against one
chat tool result at the smallest context a model runs at, and
`kb_get_document`, which carries a summary and a metadata payload, fits one
result whole. A list tool (`kb_list_recent`, `kb_corpus_overview`,
`kb_find_related`, `kb_verify_identifier`) can exceed one result with many
rows; the chat then drops whole rows from the end rather than cutting mid-JSON. Each surface counts in the unit
it sends: an MCP tool result (and the chat and research tools in process) is
escaped JSON, where every non-ASCII character takes six characters (`\uXXXX`),
so the limits count escaped characters and indentation there; a REST response is
UTF-8 JSON, so a REST summary's 1,500 characters are code points. A cut value ends in `…`, and the
metadata carries a `_truncated` list of every path it shortened or dropped. A cut
value is not a `metadata_filter` value: the filter needs the whole stored value.
The web app's own sessions over REST receive summaries whole.

If a skill or harness tries a tool outside its key scope, treat that as a
recoverable scope mismatch. The agent should continue with search and passage
reads, then tell the operator which broader capability was denied.

## MCP Setup

Use MCP for ChatGPT, Claude Desktop, Gemini CLI, and any other client that can
call remote MCP servers.

1. Set a public HTTPS URL in **Settings -> Integrations** if the client is a
   cloud connector or is not running on the same machine.
2. Create a scoped API key in **Settings -> API Keys**.
3. Use the MCP URL shown in the Integrations page.

Use `/mcp` for OAuth or clients that can send `Authorization: Bearer
YOUR_API_KEY`. For clients that cannot attach bearer headers, Harbor Clerk
supports the URL-token path form:

```text
https://your-server.example.com/t/YOUR_API_KEY
```

For same-machine local MCP clients, use the local gateway URL instead of a
public placeholder. Today that means:

- macOS native app: `https://localhost:8443/t/YOUR_API_KEY`
- Docker default: `https://localhost/t/YOUR_API_KEY`

The macOS native gateway uses a certificate signed by its own local root CA by
default. The bundled CLI shim handles that without skipping verification: it
points `HARBOR_CLERK_CA_CERT` at that root
(`~/Library/Application Support/Harbor Clerk/caddy-data/caddy/pki/authorities/local/root.crt`)
once the gateway has created it. The CLI verifies against the operating
system's trust store (the macOS keychain) and adds that root to it, so the same
shim also reaches a host with a public certificate. With a certificate you supply
(custom-certificate mode), the shim sets nothing: a public certificate verifies
as it is, and so does one from a private CA you trust in the keychain, such as
mkcert's or your company's; otherwise set `HARBOR_CLERK_CA_CERT` to that CA. A
shim installed before this shows **Re-install** in Preferences. Until it is
re-installed it keeps working: when no CA is set, the CLI adds the gateway's root
CA by itself once the file exists, whatever the URL's host, and it ignores the
`HARBOR_CLERK_INSECURE_SKIP_VERIFY=1` the old shim exports, with a note. MCP
clients that enforce system trust may
need a trusted certificate or a public HTTPS URL. Native Preferences also let
operators set the gateway hostname, choose loopback / all interfaces / a
detected Tailscale bind address, or point Caddy at certificate and private-key
files they manage themselves.

When the native gateway binds beyond loopback, it only proxies MCP API-key
paths (`/mcp` and `/t`). The web app, setup/status API, and OAuth endpoints stay
off that external listener for the first release. Use an API key for local
network or Tailscale MCP clients; cloud OAuth connector setup still needs the
separate public trusted HTTPS path.

Do not reuse a broad admin key for autonomous tools. Create a separate scoped
key per connector.

## CLI Setup

Use the CLI for shell-first agent harnesses.

1. Enable CLI access in **Harbor Clerk Server -> Preferences -> Network
   Access**. Docker/Linux operators can set `ENABLE_CLI_ACCESS=true` and
   restart the API service.
2. Install the CLI shim from the same preferences panel if running the macOS
   native app.
3. Export connection settings in the shell where the agent runs. With the
   shim, the gateway URL and its CA are already set:

```bash
export HARBOR_CLERK_API_KEY="YOUR_API_KEY"
export PATH="$HOME/.local/bin:$PATH"
```

Without the shim (Docker Compose, another machine), name the URL and the CA that
signed its certificate. The CA is added to the operating system's trust store,
never used instead of it:

```bash
export HARBOR_CLERK_URL="https://localhost"
export HARBOR_CLERK_CA_CERT="$PWD/caddy-root.crt"   # docker compose cp gateway:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
export HARBOR_CLERK_API_KEY="YOUR_API_KEY"
```

The certificate names the gateway's hostname, so `HARBOR_CLERK_URL` must use it.
The CLI always verifies the certificate: there is no option that skips the check
(#665). `--insecure` was removed, so a script that passes it now fails with
"unrecognized arguments"; pass `--ca-cert` (or set `HARBOR_CLERK_CA_CERT`)
instead. `HARBOR_CLERK_INSECURE_SKIP_VERIFY` is ignored, with a note on every
call, so if you followed earlier instructions, remove
`export HARBOR_CLERK_INSECURE_SKIP_VERIFY=1` from your shell profile.

4. Smoke test:

```bash
harbor-clerk search "contract renewal" --json
harbor-clerk find-all "renewal" --presentation full --json
```

The CLI is audit-logged as `request_type="cli_tool"`, distinct from MCP
traffic. Exit code 3 means CLI access is disabled by an admin.

## OpenClaw

Release-safe claim:

> Harbor Clerk can act as a private, cited memory layer for OpenClaw through
> MCP or CLI.

Prefer CLI for local OpenClaw runs because it matches OpenClaw's shell-first
workflow and lets the agent use the checked-in Harbor Clerk skill markdown.
Use MCP when your OpenClaw setup is already configured for MCP servers.
For local macOS native testing, use `https://localhost:8443/t/YOUR_API_KEY`.
For Tailscale or LAN testing, configure the native gateway hostname and bind
address in Preferences and keep using the `/t/YOUR_API_KEY` URL form. Docker
users can use `https://localhost/t/YOUR_API_KEY`. If the MCP client rejects the
self-signed certificate, use the CLI path or a certificate trusted by that
client.

Minimum setup:

1. Create a dedicated, scoped API key.
2. Enable CLI access and install the CLI shim.
3. Copy `skills/harbor-clerk/SKILL.md` into the OpenClaw skill location used by
   your local setup.
4. Run a smoke task that requires a cited source from the local archive.

Suggested first task:

```text
Using Harbor Clerk, find the documents that mention renewal terms, cite the
best passages, and tell me which source each passage came from.
```

Do not claim Harbor Clerk improves OpenClaw outcomes until the
[agent-memory eval](agent-memory-eval.md) has been run and the results support
that stronger claim.

## Codex

Codex is best treated as a CLI-orchestrating local agent.

1. Create a scoped API key.
2. Enable CLI access and install the CLI shim.
3. Export `HARBOR_CLERK_URL` and `HARBOR_CLERK_API_KEY` in the shell where
   Codex runs.
4. Copy the Harbor Clerk skill markdown into your local Codex skill location.

Useful first commands:

```bash
harbor-clerk search "topic or phrase" --json
harbor-clerk expand-context CHUNK_ID -n 3 --json
harbor-clerk find-all "literal or semantic query" --presentation full --json
```

## Claude Desktop and Claude Code

Claude Desktop usually uses MCP:

```json
{
  "mcpServers": {
    "harbor-clerk": {
      "url": "https://your-server.example.com/t/YOUR_API_KEY"
    }
  }
}
```

Claude Code can use MCP if configured for it:

```bash
claude mcp add harbor-clerk "https://your-server.example.com/t/YOUR_API_KEY"
```

For shell-first coding sessions, the CLI path is often simpler. Enable CLI
access, export the same environment variables shown above, and copy the Harbor
Clerk skill markdown into the local skill directory.

## ChatGPT and Other Cloud Connectors

ChatGPT-style OAuth connectors require a public HTTPS URL and will authorize
through the browser. Once connected, the cloud model calls Harbor Clerk tools
and receives retrieved snippets with citations.

An OAuth client's redirect URI must be `https`, or plain `http` to a loopback or
private-network host (a LAN or Tailscale address, or a `.local`, `.lan`,
`.internal`, `.home.arpa`, `.ts.net` or single-label name). Plain `http` to a
public host is refused at registration, and a client registered with one before
is told to re-register with an `https` URI.

Make the data boundary explicit when helping users set this up:

- The corpus stays local.
- Retrieved snippets and citation metadata can be sent to the provider.
- API keys should be scoped.
- Audit logs should be reviewed if an autonomous agent may call tools in loops.

This is different from future in-app cloud Ask/Research. In the current release,
cloud models use Harbor Clerk as a cited retrieval tool through MCP; the app's
own Ask and Research surfaces remain local-AI-first unless an explicit cloud
mode is later added.

## Troubleshooting

- **401 Unauthorized**: regenerate or re-copy the API key.
- **403 on a REST route with an API key**: the key's tier does not include the
  MCP tool that governs the route (the response names it). Raise the tier or add
  a tool override; or the route is human-only and no key reaches it.
- **403 CLI access disabled**: enable CLI access in Preferences or set
  `ENABLE_CLI_ACCESS=true` for Docker/Linux.
- **MCP client cannot attach headers**: use the URL-token form.
- **Agent cannot find expected documents**: check ingestion status and key
  document scope before changing prompts.
- **Too many tool calls**: lower per-key rate limits or narrow the document
  scope.
