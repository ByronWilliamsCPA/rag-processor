#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2025 Byron Williams
# SPDX-License-Identifier: MIT
#
# Run the built frontend image and check what only the running image can show:
# that nginx starts, sends the security headers and passes API traffic on.
#
# Usage: scripts/smoke-test-image.sh <image>
set -euo pipefail

image="${1:?usage: $0 <image>}"
here="$(cd "$(dirname "$0")" && pwd)"
prefix="rag-frontend-smoke-$$"
# The build already pulled this image, and Renovate keeps the Dockerfile current.
node_image="$(awk '/^FROM node:/ { print $2; exit }' "${here}/../Dockerfile")"
work="$(mktemp -d)"

cleanup() {
  local code=$?
  if [ "$code" -ne 0 ]; then
    echo "::group::container logs"
    docker logs "${prefix}-web" 2>&1 | tail -40 || true
    docker logs "${prefix}-app" 2>&1 | tail -40 || true
    echo "::endgroup::"
  fi
  docker rm --force "${prefix}-web" "${prefix}-app" >/dev/null 2>&1 || true
  docker network rm "$prefix" >/dev/null 2>&1 || true
  rm -rf "$work"
  exit "$code"
}
trap cleanup EXIT

fail() {
  echo "::error::$1"
  echo "--- response head"
  cat "${work}/head" || true
  echo "--- response body"
  head -c 600 "${work}/body" || true
  exit 1
}

# request <path> [curl args]: leaves the answer in $work and prints the status.
request() {
  local path="$1"
  shift
  curl --silent --show-error --noproxy '*' --max-time 20 --path-as-is \
    --dump-header "${work}/head" --output "${work}/body" --write-out '%{http_code}' \
    "$@" "${base}${path}"
}

expect_status() { [ "$2" = "$1" ] || fail "$3: expected status $1, got $2"; }
header() { tr -d '\r' <"${work}/head" | sed -n "s/^$1: //Ip"; }
expect_header() {
  local value
  value="$(header "$1")"
  # shellcheck disable=SC2053 # $2 is a pattern on purpose
  [[ "$value" == $2 ]] || fail "$3: header $1 is '${value}', expected '$2'"
}
# seen <expression>: read one value from the JSON that the stub backend returned.
seen() { python3 -c "import json,sys; print(json.load(open(sys.argv[1]))$1)" "${work}/body"; }
expect_seen() {
  local value
  value="$(seen "$1")"
  [ "$value" = "$2" ] || fail "backend saw $1 = '${value}', expected '$2'"
}

# The whole policy: matching parts of it would let a directive that blocks the app,
# or one that allows inline scripts, pass unnoticed. No browser runs here to tell.
csp="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; \
font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'self'; form-action 'self'; \
frame-ancestors 'none'"

expect_security_headers() {
  expect_header content-security-policy "$csp" "$1"
  expect_header x-frame-options DENY "$1"
  expect_header x-content-type-options nosniff "$1"
  expect_header referrer-policy strict-origin-when-cross-origin "$1"
  expect_header permissions-policy 'geolocation=()*' "$1"
}

docker network create "$prefix" >/dev/null
docker run --detach --name "${prefix}-web" --network "$prefix" --publish 127.0.0.1::80 \
  "$image" >/dev/null
base="http://$(docker port "${prefix}-web" 80/tcp | head -1)"

echo "nginx starts while there is no backend"
for _ in $(seq 1 20); do
  [ "$(request /nginx-health 2>/dev/null)" = 200 ] && break
  sleep 0.5
done
expect_status 200 "$(request /nginx-health)" "nginx health"
healthcheck="$(docker inspect --format '{{index .Config.Healthcheck.Test 1}}' "$image")"
docker exec "${prefix}-web" sh -c "$healthcheck" || fail "the image's own health check fails"

echo "Static files carry the security headers"
for path in / /index.html /favicon.svg /batches/some-client-route; do
  expect_status 200 "$(request "$path")" "$path"
  expect_security_headers "$path"
  expect_header cache-control no-cache "$path"
done
request / >/dev/null
script="$(grep -o '/assets/[^"]*\.js' "${work}/body" | head -1)"
[ -n "$script" ] || fail "index.html loads no script"
expect_status 200 "$(request "$script")" "$script"
expect_security_headers "$script"
expect_header cache-control '*immutable' "$script"
expect_status 404 "$(request /assets/gone.js)" "a missing asset"
expect_security_headers "a missing asset"

echo "Backend paths never answer with the HTML page"
for path in /api/v1/user/me /health /health/live /ws/batch/1; do
  expect_status 502 "$(request "$path")" "$path without a backend"
  expect_header content-type application/json "$path without a backend"
  expect_security_headers "$path without a backend"
done

# Once without a backend, when nginx writes an error, and again with one below.
expect_status 502 "$(request '/ws/batch/1?token=smoke-secret-token')" "/ws with a query"

echo "nginx finds a backend that starts later"
docker run --detach --name "${prefix}-app" --network "$prefix" --network-alias app \
  --volume "${here}/stub-backend.mjs:/stub-backend.mjs:ro" \
  "$node_image" node /stub-backend.mjs >/dev/null
for _ in $(seq 1 30); do
  [ "$(request /health/live)" = 200 ] && break
  sleep 1
done
expect_status 200 "$(request /health/live)" "/health/live"
expect_seen "['status']" ok

echo "Requests reach the backend unchanged"
# The dot in the last segment must not trip the rule for hidden files.
expect_status 200 "$(request '/api/v1/a%20b/.x?q=1%262' \
  --header 'Host: rag.example.com:8443' \
  --header 'Origin: https://rag.example.com:8443' \
  --header 'Cf-Access-Jwt-Assertion: test-assertion' \
  --header 'Cookie: CF_Authorization=test-cookie' \
  --header 'X-Forwarded-Proto: https')" "/api"
expect_seen "['url']" '/api/v1/a%20b/.x?q=1%262'
expect_seen "['headers']['host']" rag.example.com:8443
expect_seen "['headers']['origin']" https://rag.example.com:8443
expect_seen "['headers']['cf-access-jwt-assertion']" test-assertion
expect_seen "['headers']['cookie']" CF_Authorization=test-cookie
expect_seen "['headers']['x-forwarded-proto']" https
# One header, with the backend's value.
expect_header x-frame-options SAMEORIGIN "/api"
expect_header x-content-type-options nosniff "/api"

echo "Large uploads pass, larger ones get a JSON answer"
head -c 20971520 /dev/zero >"${work}/upload"
expect_status 200 "$(request /api/v1/ingest --data-binary "@${work}/upload")" "20 MB upload"
expect_seen "['bodyBytes']" 20971520
expect_status 413 "$(request /api/v1/ingest --request POST \
  --header 'Content-Length: 536870913')" "upload over the limit"
expect_header content-type application/json "upload over the limit"

echo "WebSocket handshakes are passed on"
# The stub hangs up after the handshake, which curl reports as an empty reply.
expect_status 101 "$(request /ws/batch/1 --http1.1 \
  --header 'Connection: Upgrade' --header 'Upgrade: websocket' \
  --header 'Sec-WebSocket-Version: 13' \
  --header 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' 2>/dev/null)" "/ws"
expect_header x-seen-url /ws/batch/1 "/ws"
# The answer to the key above, as given in RFC 6455: it shows that the key arrived.
expect_header sec-websocket-accept 's3pPLMBiTxaQ9kYGzzhZRbK+xOo=' "/ws"

echo "Query strings stay out of the logs"
expect_status 200 "$(request '/api/v1/user/me?token=smoke-secret-token')" "a query"
docker logs "${prefix}-web" >"${work}/log" 2>&1
grep -q '/ws/batch/1' "${work}/log" || fail "the log does not name the WebSocket path"
if grep -q 'smoke-secret-token' "${work}/log"; then
  fail "a query string reached the log"
fi

echo "Frontend image smoke test passed"
