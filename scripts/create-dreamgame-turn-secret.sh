#!/usr/bin/env bash
# One-off: builds apps/dreamgame/secrets/salas-turn.sops.yaml from a Cloudflare
# Realtime TURN key (dashboard > Realtime > TURN Server > Create: its Turn Token
# ID and API Token). Asks for both values without echoing them, and nothing is
# printed. Then add secrets/salas-turn.sops.yaml to apps/dreamgame/kustomization.yaml.
set -euo pipefail
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
out=apps/dreamgame/secrets/salas-turn.sops.yaml
mkdir -p "$(dirname "$out")"
read -rp "TURN key ID: " key_id
read -rsp "TURN key API token: " api_token
echo
[ -n "$key_id" ] && [ -n "$api_token" ] || { echo "both values are needed" >&2; exit 1; }
KEY_ID="$key_id" API_TOKEN="$api_token" python3 -I -c '
import json, os
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                  "metadata": {"name": "salas-turn", "namespace": "dreamgame"},
                  "stringData": {"key-id": os.environ["KEY_ID"],
                                 "api-token": os.environ["API_TOKEN"]}}))
' | sops --encrypt --input-type json --output-type yaml --filename-override "$out" /dev/stdin > "$out.new"
mv "$out.new" "$out"
echo "wrote $out"
