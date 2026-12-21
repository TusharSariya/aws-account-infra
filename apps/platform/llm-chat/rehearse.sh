#!/usr/bin/env bash
set -euo pipefail
umask 077
test "$#" = 2 || { echo "usage: rehearse.sh PRIVATE_AGE_IDENTITY ENCRYPTED_SNAPSHOT" >&2; exit 1; }
key=$(realpath "$1")
snapshot=$(realpath "$2")
cd "$(dirname "$0")"
pg=pgvector/pgvector@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061
webui=ghcr.io/open-webui/open-webui@sha256:60a7f8f23f1bbc06771a55c304d2144c0839ecd0733dd19c564e80867ee00e40
id=$(docker run -d --rm --network none --log-driver none \
    --tmpfs /var/lib/postgresql/data:rw,size=512m -e POSTGRES_HOST_AUTH_METHOD=trust "$pg")
trap 'docker rm -f "$id" >/dev/null' EXIT
for _ in {1..45}; do
    if docker exec "$id" pg_isready -h 127.0.0.1 -U postgres >/dev/null; then break; fi
    sleep 1
done
docker exec -i "$id" psql -h 127.0.0.1 -v ON_ERROR_STOP=1 -U postgres <<'SQL'
CREATE SCHEMA extensions;
CREATE EXTENSION vector SCHEMA extensions;
CREATE ROLE chat_runtime LOGIN;
CREATE SCHEMA chat AUTHORIZATION chat_runtime;
GRANT USAGE ON SCHEMA extensions TO chat_runtime;
ALTER ROLE chat_runtime SET search_path TO chat,extensions;
SQL
run_isolated() {
    docker run -i --rm --platform linux/amd64 --network "container:$id" --log-driver none \
        -e DATABASE_URL=postgresql://chat_runtime@127.0.0.1/postgres -e DATABASE_SCHEMA=chat \
        -e PYTHONPATH=/app/backend -e OFFLINE_MODE=true -e PYTHONDONTWRITEBYTECODE=1 --tmpfs /objects:rw,size=128m \
        --read-only --tmpfs /tmp:rw,size=256m --tmpfs /app/backend/data:rw,size=256m \
        -v "$PWD/../../../charts/homelab-llm-chat/chat_activity.py:/opt/chat-activity/chat_activity.py:ro" \
        -v "$PWD:/rehearsal:ro" --entrypoint python3 "$webui" "/rehearsal/$1"
}
run_isolated migrate.py </dev/null
python3 backup.py verify --identity "$key" "$snapshot"
age -d -i "$key" "$snapshot" | run_isolated transfer.py

for _ in 1 2; do
    age -d -i "$key" "$snapshot" | run_isolated boot.py
done
