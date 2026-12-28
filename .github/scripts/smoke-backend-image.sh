#!/usr/bin/env bash
# Start a built backend image as docker-compose.prod.yml does (same capabilities, empty
# volumes, migrations on an empty PostgreSQL) and wait for /health. Then dump the database
# with the image's own pg_dump into BACKUP_DIR, which in-app backup needs.
#
# Usage: smoke-backend-image.sh IMAGE
set -euo pipefail

image=${1:?usage: smoke-backend-image.sh IMAGE}
root=$(cd "$(dirname "$0")/../.." && pwd)
postgres_image=$(awk '/^FROM /{print $2; exit}' "$root/postgres/Dockerfile")
name=kgdb-smoke
port=18000

cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then docker logs --tail 100 "$name-backend" || true; fi
  docker rm -f "$name-backend" "$name-db" >/dev/null 2>&1 || true
  docker volume rm "$name-cache" "$name-data" >/dev/null 2>&1 || true
  docker network rm "$name" >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT

docker network create "$name" >/dev/null
docker run -d --name "$name-db" --network "$name" \
  -e POSTGRES_USER=kidney_user -e POSTGRES_PASSWORD=smoke -e POSTGRES_DB=kidney_genetics \
  "$postgres_image" >/dev/null
# Over TCP: the image's temporary init server listens on the socket only
for _ in $(seq 60); do
  docker exec "$name-db" pg_isready -q -h 127.0.0.1 -U kidney_user && break
  sleep 1
done

docker run -d --name "$name-backend" --network "$name" -p "127.0.0.1:$port:8000" \
  --cap-drop ALL --security-opt no-new-privileges:true \
  -v "$name-cache:/app/.cache" -v "$name-data:/app/data" \
  -e DATABASE_URL="postgresql://kidney_user:smoke@$name-db:5432/kidney_genetics" \
  -e POSTGRES_PASSWORD=smoke -e ADMIN_PASSWORD='Smoke!Test2026' \
  -e JWT_SECRET_KEY=smoke-test-jwt-secret-key-at-least-32-characters \
  -e ENVIRONMENT=production -e AUTO_UPDATE_ENABLED=false \
  -e EXPORT_DIR=/app/data/exports -e BACKUP_DIR=/app/data/backups \
  "$image" >/dev/null

healthy=
for _ in $(seq 120); do
  if curl -fsS "http://127.0.0.1:$port/health" 2>/dev/null; then healthy=1; echo; break; fi
  if [ "$(docker inspect -f '{{.State.Running}}' "$name-backend")" != true ]; then
    echo "Backend container stopped before it was healthy" >&2
    exit 1
  fi
  sleep 1
done
if [ -z "$healthy" ]; then echo "Backend not healthy after 120 s" >&2; exit 1; fi

docker exec -e PGPASSWORD=smoke "$name-backend" sh -euc '
  mkdir -p "$EXPORT_DIR" "$BACKUP_DIR"
  pg_dump --host='"$name"'-db --username=kidney_user --dbname=kidney_genetics --format=custom --file="$BACKUP_DIR/smoke.dump"
  pg_restore --list "$BACKUP_DIR/smoke.dump" >/dev/null
  psql --version'
echo "Smoke test passed: $image"
