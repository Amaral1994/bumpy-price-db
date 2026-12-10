#!/usr/bin/env bash
# Verify the Cache API works on *.pages.dev before any read-API code is written.
#
#   1) cd infra/pages-cache-smoke
#      npx wrangler pages deploy . --project-name bumpy-cache-smoke
#   2) bash scripts/smoke_cache.sh https://bumpy-cache-smoke.pages.dev
#
# PASS means edge caching is real on pages.dev and the architecture holds.
# FAIL means the read API needs a custom domain and the plan must change before P5.
set -euo pipefail

BASE="${1:?usage: smoke_cache.sh https://<project>.pages.dev}"
URL="$BASE/cache-test"

echo "probing $URL"
for i in 1 2 3; do
  out=$(curl -fsS -D /tmp/smoke_h_$i "$URL")
  state=$(grep -i '^x-smoke-cache:' /tmp/smoke_h_$i | tr -d '\r' | awk '{print $2}')
  nonce=$(printf '%s' "$out" | sed -n 's/.*"nonce":"\([^"]*\)".*/\1/p')
  echo "  attempt $i: ${state:-?}  nonce=${nonce:0:8}"
  eval "state_$i=$state nonce_$i=$nonce"
  sleep 2
done

echo
if [[ "${state_2:-}" == "HIT" && "${nonce_1:-x}" == "${nonce_2:-y}" ]]; then
  echo "PASS — Cache API is functional on pages.dev; the caching design stands."
  exit 0
fi
echo "FAIL — no cache hit on pages.dev."
echo "       The read API will need a custom domain. Revisit P5 before building it."
exit 1
