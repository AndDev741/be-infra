#!/usr/bin/env bash
# One-off: writes the Secrets of apps/bebots. Nothing is printed.
#   create-bebots-secrets.sh app [secret.key]   the key that opens beBots' saved passwords, and the
#                                               backup's settings, copied from beconscient-backup
#   create-bebots-secrets.sh ghcr               asks for a GitHub token (classic, only read:packages)
#                                               with which the server downloads the private images
set -euo pipefail
cd "$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
dir=apps/bebots/secrets; mkdir -p "$dir"
seal() { sops --encrypt --input-type json --output-type yaml --filename-override "$dir/$1" /dev/stdin > "$dir/$1.new" && mv "$dir/$1.new" "$dir/$1" && echo "wrote $dir/$1"; }
case "${1:-}" in
  app)
    key="${2:-$HOME/andP/be-bots/data/secret.key}"
    python3 -I -c '
import json, sys
k = open(sys.argv[1]).read().strip(); assert len(bytes.fromhex(k)) == 32
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": {"name": "bebots", "namespace": "bebots"}, "stringData": {"BEBOTS_KEY": k}}))' "$key" | seal bebots.sops.yaml
    ssh andre@beyou-server kubectl -n beconscient get secret beconscient-backup -o json | python3 -I -c '
import json, sys
d = json.load(sys.stdin)["data"]
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "Opaque", "metadata": {"name": "bebots-backup", "namespace": "bebots"},
                  "data": {k: d[k] for k in ("RESTIC_REPOSITORY", "RESTIC_PASSWORD", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")}}))' | seal bebots-backup.sops.yaml ;;
  ghcr)
    read -rsp "GitHub token: " token; echo
    curl -fsS -o /dev/null -u "AndDev741:$token" "https://ghcr.io/token?service=ghcr.io&scope=repository:anddev741/bebots:pull" || { echo "GitHub refused that token" >&2; exit 1; }
    TOKEN="$token" python3 -I -c '
import base64, json, os
u, t = "AndDev741", os.environ["TOKEN"].strip()
c = {"auths": {"ghcr.io": {"username": u, "password": t, "auth": base64.b64encode(f"{u}:{t}".encode()).decode()}}}
print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "kubernetes.io/dockerconfigjson", "metadata": {"name": "ghcr", "namespace": "bebots"}, "stringData": {".dockerconfigjson": json.dumps(c)}}))' | seal ghcr.sops.yaml ;;
  *) sed -n '2,7p' "$0"; exit 2 ;;
esac
