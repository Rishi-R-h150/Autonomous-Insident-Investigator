#!/usr/bin/env bash
# Record and apply a deploy to a sandbox service through the deploy registry.
#
#   ./sandbox/deploy.sh payments v1.9.1 '{"pool_size": 50, "leak_connections": false}' "Fix leak"
#
# Arguments: SERVICE VERSION [CONFIG_JSON] [REASON]. Omit CONFIG_JSON to keep the current config.
set -euo pipefail

if [[ $# -lt 2 ]]; then
  echo "usage: $0 SERVICE VERSION [CONFIG_JSON] [REASON]" >&2
  exit 2
fi

SERVICE=$1
VERSION=$2
CONFIG=${3:-null}
REASON=${4:-}
URL=${FAULT_INJECTOR_URL:-http://localhost:8090}
SHA=$(git rev-parse --short HEAD 2>/dev/null || echo unknown)
BY=${DEPLOYED_BY:-${USER:-manual}}

payload=$(python3 -c 'import json,sys; print(json.dumps({"service":sys.argv[1],"version":sys.argv[2],"config":json.loads(sys.argv[3]),"git_sha":sys.argv[4],"deployed_by":sys.argv[5],"reason":sys.argv[6] or None}))' \
  "$SERVICE" "$VERSION" "$CONFIG" "$SHA" "$BY" "$REASON")

curl --fail-with-body -sS -X POST "$URL/deployments" -H 'content-type: application/json' -d "$payload"
echo
