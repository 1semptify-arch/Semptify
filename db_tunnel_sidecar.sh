#!/bin/sh
# DB tunnel sidecar — forwards 127.0.0.1:5432 through the Cloudflare Tunnel
# named by $SEMPTIFY_DB_TUNNEL_HOST to the HP-box Postgres (CT103).
# Started by the production Dockerfile CMD when SEMPTIFY_DB_TUNNEL_HOST is set.
# If cloudflared dies the local port dies and the app runs in degraded mode;
# the wait below is deliberately non-fatal so the app still boots.
set -u

HOST="${SEMPTIFY_DB_TUNNEL_HOST:?SEMPTIFY_DB_TUNNEL_HOST is required}"

cloudflared access tcp --hostname "$HOST" --url 127.0.0.1:5432 &
CF_PID=$!

python - <<'PY'
import socket, sys, time
for _ in range(120):  # ~60s ceiling for tunnel + origin connect
    try:
        socket.create_connection(("127.0.0.1", 5432), 2).close()
        sys.exit(0)
    except OSError:
        time.sleep(0.5)
print("db_tunnel_sidecar: 127.0.0.1:5432 not accepting after ~60s", file=sys.stderr)
sys.exit(0)
PY

wait "$CF_PID"
