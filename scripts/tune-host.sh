#!/usr/bin/env bash
# Memory settings of the node itself, which Flux cannot reach. Run as root on
# beyou-server, once, and again after reinstalling it. Running it twice is safe.
#
#   scp scripts/tune-host.sh andre@100.84.1.88:
#   ssh -t andre@100.84.1.88 sudo ./tune-host.sh
#
# Why: pods cannot swap, so whenever memory got tight the kernel swapped out k3s,
# which holds the API server and the kubelet. The kubelet's probes then timed out
# and it killed healthy pods, 21 of them at 08:31 on 2026-12-30 with 1.2 GB still
# available. k3s restarts at the end: the API is away for about a minute and the
# pods keep running.
set -euo pipefail

[ "$(id -u)" = 0 ] || { echo "Run it with sudo." >&2; exit 1; }
[ -f /etc/systemd/system/k3s.service ] || { echo "No k3s on this machine." >&2; exit 1; }

install -d /etc/systemd/system/k3s.service.d /etc/systemd/system/system.slice.d

# GOGC: about 545 MB of k3s's heap is in use, and Go's default lets it double
# before it cleans up. 50 stops it at one and a half times. GOMEMLIMIT is a soft
# ceiling: near it Go cleans more often, it never fails an allocation.
cat > /etc/systemd/system/k3s.service.d/10-memory.conf <<'EOF'
[Service]
Environment=GOGC=50
Environment=GOMEMLIMIT=1200MiB
MemorySwapMax=0
MemoryLow=1600M
EOF

# MemoryLow counts only as far as the parent has it too.
cat > /etc/systemd/system/system.slice.d/10-memory.conf <<'EOF'
[Slice]
MemoryLow=1800M
EOF

# swappiness: drop file cache before swapping programs out.
# watermark_scale_factor: start freeing memory in the background about 80 MB
# earlier, so a pod that starts does not have to wait for it.
cat > /etc/sysctl.d/90-memory.conf <<'EOF'
vm.swappiness = 10
vm.watermark_scale_factor = 125
EOF
sysctl -q -p /etc/sysctl.d/90-memory.conf

# Nothing runs in Docker here. Its socket stays, so a `docker` command still
# starts it. Images and volumes are left alone.
if systemctl is-active -q docker.service && [ -z "$(docker ps -q)" ]; then
  systemctl disable -q docker.service containerd.service
  systemctl stop docker.service containerd.service
fi

systemctl daemon-reload
echo "Restarting k3s..."
systemctl restart k3s
for _ in $(seq 60); do
  k3s kubectl get --raw /readyz >/dev/null 2>&1 && break
  sleep 2
done
k3s kubectl wait --for=condition=Ready node --all --timeout=60s

cg=/sys/fs/cgroup/system.slice
ok=1
check() { if [ "$2" = "$3" ]; then echo "ok    $1 = $2"; else echo "WRONG $1 = $2, expected $3"; ok=0; fi; }
check "k3s memory.swap.max" "$(cat $cg/k3s.service/memory.swap.max)" 0
check "k3s memory.low" "$(cat $cg/k3s.service/memory.low)" $((1600 * 1048576))
check "system.slice memory.low" "$(cat $cg/memory.low)" $((1800 * 1048576))
check "vm.swappiness" "$(cat /proc/sys/vm/swappiness)" 10
check "vm.watermark_scale_factor" "$(cat /proc/sys/vm/watermark_scale_factor)" 125
check "k3s GOGC" "$(k3s kubectl get --raw /metrics | awk '$1 == "go_gc_gogc_percent" { print $2 }')" 50
free -m
[ "$ok" = 1 ]
