#!/usr/bin/env bash
# Installs or updates the RSVP app on the server. Run as root from the upload folder.
# Optional env overrides: RSVP_CAPACITY, RSVP_MAX_PARTY, RSVP_DEADLINE (YYYY-MM-DD).
# Existing settings and the admin password are kept on redeploy; rsvp.db is never touched.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
APP=/opt/wedding-rsvp
ENVF=/etc/wedding-rsvp.env

command -v python3 >/dev/null || { apt-get update -qq && apt-get install -y -qq python3; }
python3 -c 'import sys, sqlite3; assert sys.version_info >= (3, 8) and sqlite3.sqlite_version_info >= (3, 24)' \
  || { echo "ERROR: need Python 3.8+ with SQLite 3.24+ (Ubuntu 20.04 or newer)"; exit 1; }

id rsvp >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin rsvp
mkdir -p "$APP"
install -m 644 "$SRC/app.py" "$SRC/index.html" "$SRC/Seruling_Bagaikan_Sakti_arranged_v3.mp3" "$APP/"
chown -R rsvp:rsvp "$APP"

get() { [ -f "$ENVF" ] && sed -n "s/^$1=//p" "$ENVF" || true; }
KEY=$(get RSVP_ADMIN_KEY)
[ -n "$KEY" ] || KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')
CAP=${RSVP_CAPACITY:-$(get RSVP_CAPACITY)}
MAXP=${RSVP_MAX_PARTY:-$(get RSVP_MAX_PARTY)}
DL=${RSVP_DEADLINE:-$(get RSVP_DEADLINE)}
INV=${RSVP_REQUIRE_INVITE:-$(get RSVP_REQUIRE_INVITE)}
URL=${RSVP_PUBLIC_URL:-$(get RSVP_PUBLIC_URL)}
(
  umask 077
  cat > "$ENVF" <<EOF
RSVP_ADMIN_KEY=$KEY
RSVP_CAPACITY=${CAP:-1000}
RSVP_MAX_PARTY=${MAXP:-2}
RSVP_DEADLINE=$DL
RSVP_REQUIRE_INVITE=${INV:-1}
RSVP_PUBLIC_URL=$URL
EOF
)

install -m 644 "$SRC/rsvp.service" /etc/systemd/system/rsvp.service
systemctl daemon-reload
systemctl enable -q rsvp
systemctl restart rsvp

for _ in $(seq 20); do
  if python3 -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:8081/api/config", timeout=1)' 2>/dev/null; then
    UP=1; break
  fi
  sleep 0.5
done
if [ -z "${UP:-}" ]; then
  echo "ERROR: app did not start. Logs:"; journalctl -u rsvp -n 30 --no-pager; exit 1
fi

echo
echo "== RSVP app is running on 127.0.0.1:8081"
echo "   settings:       $ENVF"
echo "   capacity=${CAP:-1000} max_party=${MAXP:-2} deadline=${DL:-none} invite_only=${INV:-1} public_url=${URL:-auto}"
echo "   admin password: $KEY"
echo
if systemctl is-active -q nginx 2>/dev/null; then
  if grep -rqs "127.0.0.1:8081" /etc/nginx/; then
    echo "== nginx already proxies to the app. Done."
  else
    echo "== nginx is running but not linked to the app yet. Site configs:"
    grep -rls "server_name" /etc/nginx/sites-enabled/ /etc/nginx/conf.d/ 2>/dev/null | sed 's/^/   /'
    echo "   Add the 'location /rsvp/' block from deploy/nginx-snippet.conf, then: nginx -t && systemctl reload nginx"
  fi
elif systemctl is-active -q caddy 2>/dev/null; then
  if grep -rqs "127.0.0.1:8081" /etc/caddy/; then
    echo "== Caddy already proxies to the app. Done."
  else
    echo "== Caddy is running but not linked to the app yet."
    echo "   Add the block from deploy/caddy-snippet.conf to /etc/caddy/Caddyfile, then:"
    echo "   caddy validate --config /etc/caddy/Caddyfile && systemctl reload caddy"
  fi
else
  echo "== No nginx or Caddy detected. Running web servers:"
  for s in apache2 caddy httpd docker; do systemctl is-active -q "$s" 2>/dev/null && echo "   $s"; done
fi

rm -rf "$SRC"
