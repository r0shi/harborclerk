#!/usr/bin/env bash
# Fresh-volume Docker smoke test for a release candidate.
#
# Builds the Compose stack from this checkout under its own project name
# (hcsmoke) on a non-default gateway port, sets up a throwaway admin, downloads
# a small local model, then runs scripts/docker_smoke.py: ingest (with OCR and
# a heading outline), Search, Find All, citations, uploads, MCP with a scoped
# key, Ask and Research. The acceptance suite cannot target Compose, so this
# is the end-to-end check the Docker deployment gets. See
# docs/release-smoke-test.md.
#
# Usage: scripts/docker-smoke.sh            # build, run, tear down
#        SMOKE_KEEP=1 scripts/docker-smoke.sh  # leave the stack up afterwards
#
# Env:
#   SMOKE_PORT   host port for the gateway (default 18443; 443 is often taken,
#                and the native app uses 8443)
#   SMOKE_MODEL  local model to download for Ask/Research (default qwen35-4b)
#   DOCKER_HOST  as usual; on colima: unix://$HOME/.colima/default/docker.sock
#
# Needs ~60 GB free on the Docker VM disk. Every run starts from empty volumes
# (`down -v` on the hcsmoke project only), and the watched folder is
# data/smoke-watch/ in this checkout, mounted over /data/watch, so the
# checkout's own data/watch is never touched.
set -uo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
cd "$ROOT"
PORT=${SMOKE_PORT:-18443}
MODEL=${SMOKE_MODEL:-qwen35-4b}
BASE="https://localhost:$PORT"
WORK=$(mktemp -d)
chmod 700 "$WORK"
WATCH="$ROOT/data/smoke-watch"

# A disposable master key, secret and admin for this stack only. They live in
# $WORK and are deleted with it. The stack reads only this env file, built from
# .env.example, never the checkout's .env, so a run neither depends on nor
# touches local settings.
python3 - "$ROOT/.env.example" "$WORK" <<'PY'
import base64, os, pathlib, re, secrets, sys
env, work = pathlib.Path(sys.argv[1]).read_text(), pathlib.Path(sys.argv[2])
master = base64.b64encode(os.urandom(32)).decode()
env = re.sub(r"^SECRET_KEY=.*$", "SECRET_KEY=" + secrets.token_urlsafe(32), env, flags=re.M)
env = re.sub(r"^HARBOR_CLERK_MASTER_KEY=.*$", "HARBOR_CLERK_MASTER_KEY=" + master, env, flags=re.M)
(work / "smoke.env").write_text(env)
(work / "admin").write_text(f"smoke-{secrets.token_hex(4)}@example.com\n{secrets.token_urlsafe(18)}\n")
PY
chmod 600 "$WORK/smoke.env" "$WORK/admin"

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

export COMPOSE_PARALLEL_LIMIT=1
DC=(docker compose -p hcsmoke --env-file "$WORK/smoke.env" -f docker-compose.yml -f "$WORK/override.yml")

cleanup() {
  if [ -z "${SMOKE_KEEP:-}" ]; then
    "${DC[@]}" down -v --remove-orphans >/dev/null 2>&1
  else
    echo "== SMOKE_KEEP set: stack left up on $BASE (project hcsmoke)"
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

echo "== commit $(git rev-parse --short HEAD)$(git diff --quiet HEAD || echo ' (dirty)')"
"${DC[@]}" down -v --remove-orphans 2>&1 | tail -1
rm -rf "$WATCH" && mkdir -p "$WATCH"

# Compose's bake builds every target at once, and five services share
# docker/app.Dockerfile: each extracts the same large layers in parallel and
# can fill the VM disk. Build one service at a time; the rest hit the cache.
for svc in app watcher worker-io worker-cpu worker-llm embedder reranker; do
  if ! "${DC[@]}" build "$svc" >>"$WORK/build.log" 2>&1; then
    echo "BUILD FAILED ($svc)"; tail -30 "$WORK/build.log"; exit 1
  fi
  echo "   built $svc"
done

"${DC[@]}" up -d 2>&1 | tail -1
healthy=
for _ in $(seq 1 60); do
  if curl -sk "$BASE/api/system/health" 2>/dev/null | grep -q '"status":"healthy"'; then healthy=1; break; fi
  sleep 10
done
[ -n "$healthy" ] || { echo "stack not healthy after 10 minutes"; "${DC[@]}" ps; exit 1; }
# A guard against talking to some other instance on this port.
curl -sk "$BASE/api/system/health" | grep -q '"build":"dev"' || { echo "refusing: $BASE is not this Compose stack"; exit 1; }
echo "== healthy"

json_creds() { python3 -c 'import json,sys; l=open(sys.argv[1]).read().split(); print(json.dumps({"email":l[0],"password":l[1]}))' "$WORK/admin"; }
code=$(curl -sk -o /dev/null -w '%{http_code}' -X POST "$BASE/api/setup" -H 'content-type: application/json' -d "$(json_creds)")
[ "$code" = 200 ] || [ "$code" = 201 ] || { echo "setup failed: HTTP $code"; exit 1; }
TOK=$(curl -sk -X POST "$BASE/api/auth/login" -H 'content-type: application/json' -d "$(json_creds)" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')
curl -sk -o /dev/null -w "== model download ($MODEL): HTTP %{http_code}\n" -X POST \
  -H "Authorization: Bearer $TOK" "$BASE/api/chat/models/$MODEL/download"
state=
for _ in $(seq 1 90); do
  state=$(curl -sk -H "Authorization: Bearer $TOK" "$BASE/api/chat/models/status" \
    | python3 -c 'import sys,json; print(json.load(sys.stdin).get("state"))')
  [ "$state" = ready ] && break
  sleep 10
done
echo "== model state: $state"

"${DC[@]}" cp gateway:/data/caddy/pki/authorities/local/root.crt "$WORK/caddy-root.crt" >/dev/null 2>&1 \
  || { echo "could not copy Caddy's root CA"; exit 1; }
# Sync before setting SSL_CERT_FILE: uv honours it, and Caddy's CA alone cannot verify PyPI.
uv sync --python 3.12 --extra test -q || exit 1
SMOKE_BASE=$BASE SMOKE_CREDS="$WORK/admin" SMOKE_MODEL=$MODEL SMOKE_WATCH="$WATCH" \
  SSL_CERT_FILE="$WORK/caddy-root.crt" uv run --no-sync python -m scripts.docker_smoke
rc=$?

echo "== log scan (Traceback / ERROR / CRITICAL):"
"${DC[@]}" logs --no-color 2>&1 | grep -E 'Traceback|\bERROR\b|CRITICAL' | grep -v healthcheck | head -20
echo "== smoke exit: $rc"
exit $rc
