#!/usr/bin/env bash
# Exercise the packaged files, authentication boundary and real PostgreSQL search.
set -euo pipefail
: "${1:?image required}"
network="portal-$(openssl rand -hex 8)"
db="$network-db"
app="$network-app"
cleanup() {
  docker rm -fv "$app" "$db" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null
}
docker network create --internal "$network" >/dev/null
trap cleanup EXIT
export POSTGRES_PASSWORD
POSTGRES_PASSWORD=$(openssl rand -hex 20)
docker run -d --name "$db" --network "$network" --network-alias database \
  -e POSTGRES_PASSWORD postgres@sha256:b05ed042e6779f57c6a9b67eb475035c254a7ac8b6dfb1280491aa5bd83da3b8 \
  bash -ec 'openssl req -new -x509 -nodes -days 1 -subj /CN=database -addext subjectAltName=DNS:database,DNS:github.invalid,DNS:kubernetes.default.svc -keyout /tmp/key -out /tmp/crt
    chown postgres /tmp/key && chmod 600 /tmp/key
    exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/crt -c ssl_key_file=/tmp/key' >/dev/null
sql() { docker exec "$db" psql -U postgres -At -v ON_ERROR_STOP=1 -c "$1"; }
for _ in {1..60}; do
  if docker exec "$db" pg_isready -h localhost -U postgres >/dev/null; then break; fi
  sleep 1
done
sql 'CREATE ROLE portal LOGIN' >/dev/null
sql "ALTER ROLE portal PASSWORD '$POSTGRES_PASSWORD'" >/dev/null
for plugin in app auth catalog kubernetes permission search user-settings; do
  sql "CREATE SCHEMA \"portal_$plugin\" AUTHORIZATION portal" >/dev/null
done
export PGPASSWORD="$POSTGRES_PASSWORD" PG_CA_PEM
PG_CA_PEM=$(docker exec "$db" cat /tmp/crt)
docker run -d --platform linux/amd64 --name "$app" --network "$network" --network-alias portal --read-only \
  --tmpfs /tmp:size=128m --memory=640m --cpus=1 --cap-drop ALL \
  -e NODE_OPTIONS=--max-old-space-size=320 -e PORTAL_URL=https://portal.invalid \
  -e PGUSER=portal -e PGHOST=database -e PG_CA_PEM -e PGPASSWORD \
  --tmpfs /var/run/secrets/kubernetes.io/serviceaccount:rw,uid=1000,size=1m \
  -e GITHUB_CLIENT_ID=fixture -e GITHUB_CLIENT_SECRET=fixture --entrypoint sh "$1" -ec '
    mount=/var/run/secrets/kubernetes.io/serviceaccount
    printf "%s" "$PG_CA_PEM" > "$mount/ca.crt"
    printf fixture > "$mount/token"
    export NODE_EXTRA_CA_CERTS="$mount/ca.crt"
    echo "auth: {providers: {github: {production: {enterpriseInstanceUrl: https://github.invalid}}}}" >/tmp/fixture.yaml
    exec node packages/backend --config app-config.yaml --config /tmp/fixture.yaml' >/dev/null
status() {
  docker exec "$db" bash -ec '
    exec 3<>"/dev/tcp/$1/7007"
    printf "GET %s HTTP/1.1\r\nHost: portal.invalid\r\nConnection: close\r\n\r\n" "$2" >&3
    read -r _ status _ <&3
    echo "$status"
  ' bash "$app" "$1"
}
for _ in {1..120}; do
  if [[ $(status /.backstage/health/v1/readiness 2>/dev/null) == 200 ]]; then break; fi
  if [[ $(docker inspect -f '{{.State.Running}}' "$app") != true ]]; then exit 1; fi
  sleep 2
done
[[ $(status /.backstage/health/v1/readiness) == 200 ]]
[[ $(status /api/catalog/entities) == 401 ]]
[[ $(status /api/kubernetes/chat-status) == 401 ]]
[[ $(sql "SELECT bool_and(ssl) FROM pg_stat_ssl JOIN pg_stat_activity USING (pid) WHERE usename='portal'") == t ]]
for _ in {1..90}; do
  if [[ $(sql 'SELECT count(*) FROM portal_search.documents') -ge 22 ]]; then break; fi
  sleep 2
done
[[ $(sql 'SELECT count(*) FROM portal_catalog.final_entities') -ge 22 ]]
[[ $(sql 'SELECT count(*) FROM portal_search.documents') -ge 22 ]]
architecture=$(docker info --format '{{.Architecture}}')
echo "Docker server architecture: $architecture"
echo "Cold peak memory in bytes"
docker exec "$app" cat /sys/fs/cgroup/memory.peak
export FIXTURE_KEY FIXTURE_CERT="$PG_CA_PEM"
FIXTURE_KEY=$(docker exec "$db" cat /tmp/key)
docker run -i --rm --platform linux/amd64 --network "$network" --read-only --cap-drop ALL \
  --cap-add NET_BIND_SERVICE --network-alias github.invalid --network-alias kubernetes.default.svc \
  -e FIXTURE_KEY -e FIXTURE_CERT --entrypoint node "$1" --input-type=module <"$(dirname "$0")/access-smoke.mjs"
[[ $(status /.backstage/health/v1/readiness) == 200 ]]
[[ $(docker exec "$app" cat /sys/fs/cgroup/memory.max) == 671088640 ]]
peak=$(docker exec "$app" cat /sys/fs/cgroup/memory.peak)
echo "Portal peak memory in bytes"
echo "$peak"
if [[ "$architecture" == x86_64 || "$architecture" == amd64 ]]; then
  # Preserve 64 MiB above the native peak within the 352 MiB request.
  if [[ ! "$peak" =~ ^[1-9][0-9]*$ ]] || (( peak > 288 * 1024 * 1024 )); then
    echo "Native portal memory exceeds its sizing budget or was unavailable" >&2
    exit 1
  fi
elif [[ ${GITHUB_ACTIONS:-false} == true ]]; then
  echo "The release benchmark requires a native AMD64 Docker host" >&2
  exit 1
fi
