#!/usr/bin/env bash
# TUS upload index.html to aiob.sonoato.net + cache clear. No secrets in argv of the outer shell.
#
# Local maintenance tool (NOT deployed to the server; the site serves index.html only).
# Contract: wiki/sites/aiob.sonoato.net.md 部署與更新流程. Requires ~/.secrets/hostinger_api_token (600).
set -euo pipefail

cd "$(dirname "$0")/.."

TOKEN=$(cat ~/.secrets/hostinger_api_token)
API="https://developers.hostinger.com/api/hosting/v1"
USER="u598147296"
DOMAIN="aiob.sonoato.net"
FILE="index.html"
SIZE=$(stat -c %s "$FILE")

AUTH_H=$(mktemp /tmp/hdr_auth.XXXX)
TUS_H=$(mktemp /tmp/hdr_tus.XXXX)
trap 'rm -f "$AUTH_H" "$TUS_H"' EXIT
chmod 600 "$AUTH_H" "$TUS_H"
printf 'Authorization: Bearer %s\n' "$TOKEN" > "$AUTH_H"

# 1. upload-urls (retry on transient [Hosting:9999])
for i in 1 2 3 4; do
  BODY=$(curl -s -X POST "$API/files/upload-urls" -H @"$AUTH_H" -H "Content-Type: application/json" \
    -d "{\"username\":\"$USER\",\"domain\":\"$DOMAIN\"}") || true
  if echo "$BODY" | grep -q '"url"'; then break; fi
  echo "upload-urls attempt $i failed: $(echo "$BODY" | head -c 120); retrying in 15s"
  sleep 15
done
echo "$BODY" | grep -q '"url"' || { echo "upload-urls failed"; exit 1; }

eval "$(echo "$BODY" | python3 -c '
import json,sys,shlex
d=json.load(sys.stdin)
print("BASE=%s" % shlex.quote(d["url"]))
print("AUTH_KEY=%s" % shlex.quote(d["auth_key"]))
print("REST_KEY=%s" % shlex.quote(d["rest_auth_key"]))
')"
echo "upload-urls OK"

# 2. TUS create + PATCH to the SAME create URL (never follow Location; 2026-12-30 fix, see wiki tus-location-phantom-success)
CREATE_URL="$BASE/index.html?override=true"
{
  echo "X-Auth: $AUTH_KEY"
  echo "X-Auth-Rest: $REST_KEY"
  echo "Tus-Resumable: 1.0.0"
  echo "Upload-Length: $SIZE"
  echo "Upload-Offset: 0"
} > "$TUS_H"

CODE=$(curl -s -o /dev/null -w '%{http_code}' -X POST "$CREATE_URL" -H @"$TUS_H")
echo "TUS create: HTTP $CODE"
[ "${CODE:0:1}" = "2" ] || { echo "TUS create failed"; exit 1; }

RESP_HDRS=$(mktemp /tmp/hdr_resp.XXXX)
trap 'rm -f "$AUTH_H" "$TUS_H" "$RESP_HDRS"' EXIT
CODE=$(curl -s -o /dev/null -D "$RESP_HDRS" -w '%{http_code}' -X PATCH "$CREATE_URL" -H @"$TUS_H" \
  -H "Content-Type: application/offset+octet-stream" --data-binary "@$FILE")
OFFSET=$(grep -i '^upload-offset:' "$RESP_HDRS" | tr -d '\r' | awk '{print $2}')
echo "TUS patch: HTTP $CODE, Upload-Offset $OFFSET / size $SIZE"
[ "${CODE:0:1}" = "2" ] && [ "$OFFSET" = "$SIZE" ] || { echo "TUS patch failed or offset mismatch"; exit 1; }

# 3. cache clear (hostinger CLI not installed; API direct)
CODE=$(curl -s -o /tmp/cache_clear_body -w '%{http_code}' -X DELETE "$API/accounts/$USER/websites/$DOMAIN/cache/clear" -H @"$AUTH_H")
echo "cache clear: HTTP $CODE $(head -c 120 /tmp/cache_clear_body)"
[ "${CODE:0:1}" = "2" ] && echo "DEPLOY OK" || echo "DEPLOY INCOMPLETE"
