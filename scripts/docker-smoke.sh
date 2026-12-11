#!/usr/bin/env bash
# Fresh-volume Docker smoke test for a release candidate.
#
# Builds the Compose stack from this checkout under a project name of its own
# (hcsmoke-<random>, so concurrent runs never share containers or volumes) on a
# non-default gateway port, then runs scripts/docker_smoke.py: a throwaway
# admin, a small local model, ingest (with OCR and a heading outline), Search,
# Find All, citations, uploads, MCP with a scoped key, Ask and Research. The
# acceptance suite cannot target Compose, so this is the end-to-end check the
# Docker deployment gets. See docs/release-smoke-test.md.
#
# Usage: scripts/docker-smoke.sh               # build, run, tear down
#        SMOKE_KEEP=1 scripts/docker-smoke.sh  # leave the stack and its credentials
#
# Env:
#   SMOKE_PORT   host port for the gateway (default 18443; 443 is often taken,
#                and the native app uses 8443). The run refuses to start if
#                anything already listens there.
#   SMOKE_MODEL  curated model id for Ask/Research (default qwen35-4b); its
#                file becomes the stack's LLM_MODEL_FILE
#   DOCKER_HOST  as usual; on colima: unix://$HOME/.colima/default/docker.sock
#
# Needs ~60 GB free on the Docker VM disk. The stack reads only an env file
# generated from .env.example, never the checkout's .env, and the variables
# docker-compose.yml interpolates are unset from this shell first. The watched
# folder is data/smoke-watch/<project>/ in this checkout, mounted over
# /data/watch, so the checkout's own data/watch is never touched. The smoke's
# Python runs in a private venv under the run's temp dir, never the checkout's
# .venv. Teardown removes only this run's project.
set -euo pipefail

# Compose prefers the shell's environment to --env-file when it interpolates, so
# an exported HARBOR_CLERK_MASTER_KEY or LLM_MODEL_FILE would reach the stack.
# Unset every variable docker-compose.yml interpolates, and the Compose
# variables that change what it starts. First, before this script sets its own.
for v in $(grep -oE '\$\{[A-Za-z_][A-Za-z0-9_]*' "$(dirname "$0")/../docker-compose.yml" | cut -c3- | sort -u) \
  COMPOSE_PROFILES COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_ENV_FILES; do
  unset "$v"
done

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
PORT=${SMOKE_PORT:-18443}
MODEL=${SMOKE_MODEL:-qwen35-4b}
BASE="https://localhost:$PORT"
PROJECT="hcsmoke-$(od -An -N4 -tx1 /dev/urandom | tr -d ' \n')"
COMMIT=$(git rev-parse --short HEAD)
DIRTY=
[ -z "$(git status --porcelain)" ] || DIRTY=-dirty
# app's BUILD_HASH: health echoes it back, which proves the API on $PORT is this project's.
BUILD_TAG="$COMMIT$DIRTY-$PROJECT"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/$PROJECT.XXXXXX")
chmod 700 "$WORK"
WATCH="$ROOT/data/smoke-watch/$PROJECT"

export COMPOSE_PARALLEL_LIMIT=1
DC=(docker compose -p "$PROJECT" --env-file "$WORK/smoke.env" -f "$ROOT/docker-compose.yml" -f "$WORK/override.yml")

cleanup() {
  local rc=$?
  trap - EXIT
  if [ -n "${SMOKE_KEEP:-}" ]; then
    echo "== SMOKE_KEEP set: project $PROJECT left up on $BASE"
    echo "   admin credentials (admin), env file and override: $WORK"
    echo "   tear down with:"
    echo "   $(printf '%q ' "${DC[@]}")down -v --remove-orphans --rmi local && rm -rf $(printf '%q' "$WORK") $(printf '%q' "$WATCH")"
  else
    if [ -f "$WORK/smoke.env" ] && ! "${DC[@]}" down -v --remove-orphans --rmi local >/dev/null 2>&1; then
      echo "warning: teardown of $PROJECT failed; inspect with: docker compose ls -a"
    fi
    rm -rf "$WORK" "$WATCH"
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# curl exits 7 when nothing accepts the connection; anything else means the port is in use.
port_free() {
  local rc=0
  curl -sk --max-time 5 -o /dev/null "https://localhost:$PORT/" 2>/dev/null || rc=$?
  [ "$rc" -eq 7 ]
}

echo "== commit $COMMIT$DIRTY, project $PROJECT, gateway $BASE"
port_free || { echo "refusing: something already listens on port $PORT (set SMOKE_PORT)"; exit 1; }

export UV_PROJECT_ENVIRONMENT="$WORK/venv"
# Sync before SSL_CERT_FILE is set: uv honours it, and Caddy's CA alone cannot verify PyPI.
uv sync --frozen --python 3.12 --extra test -q
# A fresh secret, master key and LLM_MODEL_FILE in $WORK/smoke.env, and the admin in $WORK/admin.
uv run --no-sync python -m scripts.docker_smoke prepare "$ROOT/.env.example" "$WORK" "$MODEL"
mkdir -p "$WATCH"

cat >"$WORK/override.yml" <<YAML
services:
  gateway:
    ports: !override
      - "$PORT:443"
  app:
    env_file: !override
      - $WORK/smoke.env
    environment:
      ALLOW_SOURCE_DOWNLOAD: "true"
      BUILD_HASH: "$BUILD_TAG"
    volumes:
      - $WATCH:/data/watch:ro
  worker-io:
    env_file: !override
      - $WORK/smoke.env
    volumes:
      - $WATCH:/data/watch:ro
  worker-cpu:
    env_file: !override
      - $WORK/smoke.env
    volumes:
      - $WATCH:/data/watch:ro
  worker-llm:
    env_file: !override
      - $WORK/smoke.env
  watcher:
    env_file: !override
      - $WORK/smoke.env
    volumes:
      - $WATCH:/data/watch:ro
YAML

# Compose's bake builds every target at once, and five services share
# docker/app.Dockerfile: each extracts the same large layers in parallel and
# can fill the VM disk. Build one service at a time; the rest hit the cache.
for svc in app watcher worker-io worker-cpu worker-llm embedder reranker; do
  if ! "${DC[@]}" build "$svc" >>"$WORK/build.log" 2>&1; then
    echo "BUILD FAILED ($svc)"; tail -30 "$WORK/build.log"; exit 1
  fi
  echo "   built $svc"
done

# Checked again: the build takes long enough for another stack to take the port.
port_free || { echo "refusing: something started listening on port $PORT during the build"; exit 1; }
if ! "${DC[@]}" up -d >>"$WORK/up.log" 2>&1; then
  echo "up failed:"; tail -30 "$WORK/up.log"; "${DC[@]}" ps || true; exit 1
fi
published=$("${DC[@]}" port gateway 443 2>/dev/null || true)
case "$published" in
  *":$PORT") ;;
  *) echo "refusing: $PROJECT's gateway is published on '$published', not port $PORT"; exit 1 ;;
esac

health=
deadline=$((SECONDS + 600))
while [ "$SECONDS" -lt "$deadline" ]; do
  health=$(curl -sk --max-time 10 "$BASE/api/system/health" 2>/dev/null || true)
  case "$health" in *'"status":"healthy"'*) break ;; esac
  sleep 10
done
case "$health" in
  *'"status":"healthy"'*) ;;
  *) echo "stack not healthy after 10 minutes: ${health:0:300}"; "${DC[@]}" ps || true; exit 1 ;;
esac
case "$health" in
  *"\"build\":\"$BUILD_TAG\""*) ;;
  *) echo "refusing: the API on $BASE is not $PROJECT (no build $BUILD_TAG in its health)"; exit 1 ;;
esac
echo "== healthy"

"${DC[@]}" cp gateway:/data/caddy/pki/authorities/local/root.crt "$WORK/caddy-root.crt" >/dev/null 2>&1 \
  || { echo "could not copy Caddy's root CA"; exit 1; }

rc=0
SMOKE_BASE=$BASE SMOKE_BUILD=$BUILD_TAG SMOKE_CREDS="$WORK/admin" SMOKE_MODEL=$MODEL SMOKE_WATCH="$WATCH" \
  SSL_CERT_FILE="$WORK/caddy-root.crt" uv run --no-sync python -m scripts.docker_smoke run || rc=$?

# Any Traceback, ERROR or CRITICAL line in any service fails the run. There is no
# allowlist: the clean runs this was written against logged none. If a benign
# line turns up, filter it here, narrowly, with the reason.
echo "== log scan (Traceback / ERROR / CRITICAL):"
if ! "${DC[@]}" logs --no-color >"$WORK/compose.log" 2>&1; then
  echo "FAIL [logs] could not read the stack's logs"; [ "$rc" -ne 0 ] || rc=1
fi
LOG_PATTERN='Traceback|(^|[^[:alnum:]_])(ERROR|CRITICAL)([^[:alnum:]_]|$)'
log_hits=$(grep -cE "$LOG_PATTERN" "$WORK/compose.log" || true)
if [ "${log_hits:-0}" -gt 0 ]; then
  grep -E "$LOG_PATTERN" "$WORK/compose.log" | head -20 || true
  echo "FAIL [logs] $log_hits error line(s) in the stack's logs"
  [ "$rc" -ne 0 ] || rc=1
else
  echo "PASS [logs] no error lines"
fi
echo "== smoke exit: $rc"
exit "$rc"
