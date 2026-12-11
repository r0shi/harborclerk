#!/usr/bin/env bash
# Fresh-volume Docker smoke test for a release candidate.
#
# Builds the Compose stack from this checkout under a project name of its own
# (hcsmoke-<random>, so concurrent runs never share containers or volumes) on a
# non-default gateway port bound to 127.0.0.1, then runs scripts/docker_smoke.py:
# a throwaway admin, a small local model, ingest (with OCR and a heading
# outline), Search, Find All, citations, uploads, MCP with a scoped key, Ask,
# Research, and a scan of every service's log. The acceptance suite cannot
# target Compose, so this is the end-to-end check the Docker deployment gets.
# See docs/release-smoke-test.md.
#
# Usage: scripts/docker-smoke.sh               # build, run, tear down
#        SMOKE_KEEP=1 scripts/docker-smoke.sh  # leave the stack and its credentials
#
# Env:
#   SMOKE_PORT   host port for the gateway (default 18443; 443 is often taken,
#                and the native app uses 8443). The run refuses to start if
#                anything already listens there.
#   SMOKE_MODEL  curated model id for Ask/Research (default qwen35-4b); its
#                file becomes the stack's LLM_MODEL_FILE. It must support Research.
#   DOCKER_HOST  as usual; on colima: unix://$HOME/.colima/default/docker.sock
#
# The last line of output is always `SUMMARY <json>`: the checks' results, or,
# when the run failed before they ran, the stage that failed. The exit code
# agrees with it. Run logs (build, up, every service's) go to
# data/smoke-watch/<project>/logs/ and are kept when the run fails.
#
# Needs ~60 GB free on the Docker VM disk, and the checkout on a path the Docker
# VM shares (colima shares $HOME by default). The stack reads only an env file
# generated from .env.example, never the checkout's .env, and the variables
# docker-compose.yml interpolates are unset from this shell first. The watched
# folder is data/smoke-watch/<project>/watch/ in this checkout, mounted over
# /data/watch, so the checkout's own data/watch is never touched. The smoke's
# Python runs in a private venv under the run's temp dir, never the checkout's
# .venv. Teardown removes only this run's project.
set -euo pipefail

# Everything cleanup and final_summary read exists before the traps are set, and the
# traps are set before anything that can fail (a non-git copy, mktemp), so every exit
# runs cleanup and ends in a SUMMARY line.
STAGE=setup
ROOT= WORK= RUN_DIR= WATCH= STAGING= LOGS= PROJECT= BASE= CHILD=
DC=(docker compose)

# The summary docker_smoke.py wrote, or one naming the stage that failed before it ran. Its
# "exit" is set to the script's own exit code ($1), which is what an interrupt decides: the
# Python cannot tell a SIGINT the script passed on as SIGTERM from a real one.
final_summary() {
  if [ -n "$WORK" ] && [ -s "$WORK/summary.json" ]; then
    printf 'SUMMARY %s\n' "$(sed -E '1s/"exit": -?[0-9]+/"exit": '"$1"'/' "$WORK/summary.json")"
  else
    printf 'SUMMARY {"passed": 0, "failed": 1, "exit": %d, "stage": "%s", "results": [{"area": "%s", "check": "stage completed", "ok": false, "note": "the run stopped in this stage"}]}\n' \
      "$1" "$STAGE" "$STAGE"
  fi
}

cleanup() {
  local rc=$?
  trap - EXIT
  trap '' INT TERM  # let the teardown finish
  if [ "$rc" -eq 0 ] && ! { [ -n "$WORK" ] && [ -s "$WORK/summary.json" ]; }; then rc=1; fi
  if [ -n "${SMOKE_KEEP:-}" ] && [ -n "$WORK" ]; then
    echo "== SMOKE_KEEP set: project $PROJECT left up on $BASE"
    echo "   admin credentials (admin), env file and override: $WORK"
    echo "   watch folder and logs: $RUN_DIR"
    echo "   tear down with:"
    echo "   $(printf '%q ' "${DC[@]}")down -v --remove-orphans --rmi local && rm -rf $(printf '%q' "$WORK") $(printf '%q' "$RUN_DIR")"
  else
    if [ -n "$WORK" ] && [ -f "$WORK/smoke.env" ] && ! "${DC[@]}" down -v --remove-orphans --rmi local >/dev/null 2>&1; then
      echo "warning: teardown of $PROJECT failed; inspect with: docker compose ls -a"
    fi
    if [ -n "$RUN_DIR" ]; then
      if [ "$rc" -ne 0 ] && [ -n "$(ls -A "$LOGS" 2>/dev/null)" ]; then
        rm -rf "$WATCH" "$STAGING"
        echo "== logs kept: $LOGS"
      else
        rm -rf "$RUN_DIR"
      fi
    fi
  fi
  echo "== smoke exit: $rc"
  final_summary "$rc"
  # Kept with SMOKE_KEEP: it holds the credentials and the files the printed teardown names.
  if [ -z "${SMOKE_KEEP:-}" ] && [ -n "$WORK" ]; then rm -rf "$WORK"; fi
  exit "$rc"
}

# Long commands run in the background and the script waits on them: bash runs a trap only
# between commands, so a foreground `docker compose build` or the hour-long Python run would
# hold off SIGTERM until it finished. `wait` returns at once on a signal; on_signal sends the
# child SIGTERM (a background command starts with SIGINT ignored, so SIGINT would not reach
# it), gives it 30 s to finish (the Python writes its summary), then exits 128 + the signal.
run_child() {
  "$@" &
  CHILD=$!
  local rc=0
  wait "$CHILD" || rc=$?
  CHILD=
  return "$rc"
}

on_signal() {
  trap '' INT TERM
  if [ -n "$CHILD" ] && kill -0 "$CHILD" 2>/dev/null; then
    kill -TERM "$CHILD" 2>/dev/null || true
    local waited=0
    while kill -0 "$CHILD" 2>/dev/null && [ "$waited" -lt 30 ]; do
      sleep 1
      waited=$((waited + 1))
    done
    kill -KILL "$CHILD" 2>/dev/null || true
  fi
  exit "$1"
}

trap cleanup EXIT
trap 'on_signal 130' INT
trap 'on_signal 143' TERM

# Compose prefers the shell's environment to --env-file when it interpolates, so
# an exported HARBOR_CLERK_MASTER_KEY or LLM_MODEL_FILE would reach the stack.
# Unset every variable docker-compose.yml interpolates ($VAR or ${VAR}), and the
# Compose variables that change what it starts.
for v in $(grep -oE '\$\{?[A-Za-z_][A-Za-z0-9_]*' "$(dirname "$0")/../docker-compose.yml" | tr -d '${' | sort -u) \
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
# Inside the checkout, which the Docker VM shares: the watch mount, a staging dir on the same
# filesystem (fixtures are renamed into the watch folder whole), and the run's logs.
RUN_DIR="$ROOT/data/smoke-watch/$PROJECT"
WATCH="$RUN_DIR/watch"
STAGING="$RUN_DIR/staging"
LOGS="$RUN_DIR/logs"
STAGE=preflight

export COMPOSE_PARALLEL_LIMIT=1
DC=(docker compose -p "$PROJECT" --env-file "$WORK/smoke.env" -f "$ROOT/docker-compose.yml" -f "$WORK/override.yml")

# curl exits 7 when nothing accepts the connection; anything else means the port is in use.
port_free() {
  local rc=0
  curl -sk --max-time 5 -o /dev/null "https://localhost:$PORT/" 2>/dev/null || rc=$?
  [ "$rc" -eq 7 ]
}

echo "== commit $COMMIT$DIRTY, project $PROJECT, gateway $BASE"
port_free || { echo "refusing: something already listens on port $PORT (set SMOKE_PORT)"; exit 1; }
mkdir -p "$WATCH" "$STAGING" "$LOGS"

STAGE=prepare
export UV_PROJECT_ENVIRONMENT="$WORK/venv"
# Sync before SSL_CERT_FILE is set: uv honours it, and Caddy's CA alone cannot verify PyPI.
run_child uv sync --frozen --python 3.12 --extra test -q
# A fresh secret, master key and LLM_MODEL_FILE in $WORK/smoke.env, and the admin in $WORK/admin.
run_child uv run --no-sync python -m scripts.docker_smoke prepare "$ROOT/.env.example" "$WORK" "$MODEL"

cat >"$WORK/override.yml" <<YAML
services:
  gateway:
    ports: !override
      - "127.0.0.1:$PORT:443"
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
STAGE=build
for svc in app watcher worker-io worker-cpu worker-llm embedder reranker; do
  if ! run_child "${DC[@]}" build "$svc" >>"$LOGS/build.log" 2>&1; then
    echo "BUILD FAILED ($svc)"; tail -30 "$LOGS/build.log"; exit 1
  fi
  echo "   built $svc"
done

# Checked again: the build takes long enough for another stack to take the port.
STAGE=up
port_free || { echo "refusing: something started listening on port $PORT during the build"; exit 1; }
if ! run_child "${DC[@]}" up -d >>"$LOGS/up.log" 2>&1; then
  echo "up failed:"; tail -30 "$LOGS/up.log"; "${DC[@]}" ps || true
  "${DC[@]}" logs --no-color --timestamps >"$LOGS/compose.log" 2>&1 || true
  exit 1
fi
published=$("${DC[@]}" port gateway 443 2>/dev/null || true)
case "$published" in
  *":$PORT") ;;
  *) echo "refusing: $PROJECT's gateway is published on '$published', not port $PORT"; exit 1 ;;
esac

STAGE=health
health=
deadline=$((SECONDS + 600))
while [ "$SECONDS" -lt "$deadline" ]; do
  health=$(curl -sk --max-time 10 "$BASE/api/system/health" 2>/dev/null || true)
  case "$health" in *'"status":"healthy"'*) break ;; esac
  run_child sleep 10
done
case "$health" in
  *'"status":"healthy"'*) ;;
  *)
    echo "stack not healthy after 10 minutes: ${health:0:300}"; "${DC[@]}" ps || true
    "${DC[@]}" logs --no-color --timestamps >"$LOGS/compose.log" 2>&1 || true
    exit 1 ;;
esac
# The daemon's clock, the one `docker compose logs --timestamps` uses: error lines from before
# this moment may be start-up noise (see the allowlist in docker_smoke.py).
HEALTHY_AT=$(docker info --format '{{.SystemTime}}' 2>/dev/null || true)
case "$health" in
  *"\"build\":\"$BUILD_TAG\""*) ;;
  *) echo "refusing: the API on $BASE is not $PROJECT (no build $BUILD_TAG in its health)"; exit 1 ;;
esac
echo "== healthy"

STAGE=ca
"${DC[@]}" cp gateway:/data/caddy/pki/authorities/local/root.crt "$WORK/caddy-root.crt" >/dev/null 2>&1 \
  || { echo "could not copy Caddy's root CA"; exit 1; }

# docker_smoke.py runs the checks, then scans every service's log, and writes the summary.
STAGE=run
rc=0
run_child env SMOKE_BASE="$BASE" SMOKE_BUILD="$BUILD_TAG" SMOKE_CREDS="$WORK/admin" SMOKE_MODEL="$MODEL" \
  SMOKE_WATCH="$WATCH" SMOKE_STAGING="$STAGING" SMOKE_LOGS="$LOGS" SMOKE_HEALTHY_AT="$HEALTHY_AT" \
  SMOKE_COMPOSE="$(printf '%s\n' "${DC[@]}")" SMOKE_SUMMARY_FILE="$WORK/summary.json" \
  SSL_CERT_FILE="$WORK/caddy-root.crt" uv run --no-sync python -m scripts.docker_smoke run || rc=$?
exit "$rc"
