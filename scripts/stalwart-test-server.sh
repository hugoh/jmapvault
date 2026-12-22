#!/usr/bin/env bash
# Manage a throwaway Stalwart server for the jmapvault integration tests.
# Uses Apple's `container` CLI (override with CONTAINER_BIN, e.g. docker).
set -euo pipefail

CONTAINER_BIN="${CONTAINER_BIN:-container}"
NAME="${JMAPVAULT_IT_CONTAINER:-jmapvault-stalwart-test}"
# Pinned so a run is reproducible; the tag is informative, the digest decides.
IMAGE="${JMAPVAULT_IT_IMAGE:-ghcr.io/stalwartlabs/stalwart:v1.3.0@sha256:cacbe5805cbf152002b1824421062b068e3940f5a55f329545f6caf078190f65}"
PORT="${JMAPVAULT_IT_PORT:-18080}"
ADMIN_USER="admin"
ADMIN_PASSWORD="${JMAPVAULT_IT_ADMIN_PASSWORD:-itadminpass123}"
HOSTNAME_FQDN="mail.itest.local"
DOMAIN="itest.local"
URL="http://127.0.0.1:${PORT}"

# Prints one container name per line; docker and podman have no `ls` command and
# put the name last.
names() {
  case "$(basename "$CONTAINER_BIN")" in
    docker | podman) "$CONTAINER_BIN" ps --format '{{.Names}}' "$@" ;;
    *) "$CONTAINER_BIN" ls "$@" | awk '{ print $1 }' ;;
  esac 2>/dev/null
}

is_running() {
  names | grep -qxF "$NAME"
}

exists() {
  names -a | grep -qxF "$NAME"
}

jmap_call() {
  curl -fsS -m 60 -u "${ADMIN_USER}:${ADMIN_PASSWORD}" -X POST "${URL}/jmap/" \
    -H 'Content-Type: application/json' -d "$1"
}

bootstrapped() {
  jmap_call '{"using":["urn:ietf:params:jmap:core","urn:stalwart:jmap"],"methodCalls":[["x:Domain/get",{"ids":null},"c"]]}' \
    2>/dev/null | grep -q '"x:Domain/get"'
}

wait_for_http() {
  for _ in $(seq 1 60); do
    if curl -fsS -m 2 -o /dev/null "${URL}/jmap/session" -u "${ADMIN_USER}:${ADMIN_PASSWORD}" 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  echo "Stalwart did not answer on ${URL}" >&2
  return 1
}

bootstrap() {
  local payload
  payload=$(printf '{"using":["urn:ietf:params:jmap:core","urn:stalwart:jmap"],"methodCalls":[["x:Bootstrap/set",{"update":{"singleton":{"defaultHostname":"%s","defaultDomain":"%s","requestTlsCertificate":false,"generateDkimKeys":false}}},"c"]]}' \
    "$HOSTNAME_FQDN" "$DOMAIN")
  jmap_call "$payload" >/dev/null
  sleep 2
  "$CONTAINER_BIN" stop "$NAME" >/dev/null
  "$CONTAINER_BIN" start "$NAME" >/dev/null
  wait_for_http
}

start() {
  if ! exists; then
    "$CONTAINER_BIN" run -d --name "$NAME" \
      -e "STALWART_RECOVERY_ADMIN=${ADMIN_USER}:${ADMIN_PASSWORD}" \
      -e "STALWART_PUBLIC_URL=${URL}" \
      -p "127.0.0.1:${PORT}:8080" "$IMAGE" >/dev/null
  elif ! is_running; then
    "$CONTAINER_BIN" start "$NAME" >/dev/null
  fi
  wait_for_http
  if ! bootstrapped; then
    bootstrap
  fi
  echo "Stalwart ready at ${URL}" >&2
}

stop() {
  if exists; then
    "$CONTAINER_BIN" rm -f "$NAME" >/dev/null 2>&1 || {
      "$CONTAINER_BIN" stop "$NAME" >/dev/null
      "$CONTAINER_BIN" rm "$NAME" >/dev/null
    }
  fi
  echo "Stalwart test container removed" >&2
}

status() {
  if is_running && bootstrapped; then
    echo "running at ${URL}"
  elif is_running; then
    echo "running but not bootstrapped"
    return 1
  else
    echo "not running"
    return 1
  fi
}

print_env() {
  echo "export JMAPVAULT_IT_URL=${URL} JMAPVAULT_IT_ADMIN_USER=${ADMIN_USER} JMAPVAULT_IT_ADMIN_PASSWORD=${ADMIN_PASSWORD} JMAPVAULT_IT_DOMAIN=${DOMAIN}"
}

case "${1:-}" in
  start) start ;;
  stop) stop ;;
  status) status ;;
  env) print_env ;;
  *)
    echo "usage: $0 start|stop|status|env" >&2
    exit 2
    ;;
esac
