#!/usr/bin/env bash
# Verify aiob.sonoato.net live index.html against the local repo copy. Read-only.
#
# Local maintenance tool (NOT deployed). Usage:
#   scripts/verify_live.sh            # compare live vs local index.html
#   scripts/verify_live.sh <md5>      # compare live vs an expected md5 (for delayed re-checks)
set -euo pipefail

cd "$(dirname "$0")/.."

LOCAL=index.html
LIVE=$(mktemp /tmp/live_aiob_verify.XXXX)
trap 'rm -f "$LIVE"' EXIT

curl -sf https://aiob.sonoato.net/index.html -o "$LIVE" || { echo "FAIL: cannot fetch live site"; exit 1; }

EXPECTED_MD5=${1:-$(md5sum "$LOCAL" | awk '{print $1}')}
LIVE_MD5=$(md5sum "$LIVE" | awk '{print $1}')
LOCAL_N=$(grep -c '"vid"' "$LOCAL")
LIVE_N=$(grep -c '"vid"' "$LIVE")
HERO=$(grep -o '<span class="stat-num">[0-9]*</span><span class="stat-label">集數' "$LIVE" | grep -o '[0-9]*' | head -1)

echo "md5   expected: $EXPECTED_MD5  live: $LIVE_MD5"
echo "vids  local: $LOCAL_N  live: $LIVE_N (expect live == local)"
echo "hero  集數: ${HERO:-<missing>} (expect $LOCAL_N)"

OK=1
[ "$LIVE_MD5" = "$EXPECTED_MD5" ] || { echo "FAIL: md5 mismatch"; OK=0; }
[ "$LIVE_N" = "$LOCAL_N" ] || { echo "FAIL: episode count mismatch"; OK=0; }
[ "$HERO" = "$LOCAL_N" ] || { echo "FAIL: hero count mismatch"; OK=0; }
[ "$OK" = 1 ] && echo "VERIFY OK" || { echo "VERIFY FAILED"; exit 1; }
