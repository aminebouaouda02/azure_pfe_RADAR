#!/usr/bin/env bash
# PFE Radar — daily collection into the Azure PostgreSQL database.
#
# Why not on the VM itself: pfedaba.ma returns 403 to datacenter IPs
# (verified 2026-12-05 from both Azure Austria and Oracle Marseille),
# so the collector runs from Rio's environment, where the public API
# answers, and writes to the production PostgreSQL through an SSH
# tunnel that is opened for the run and closed right after.
set -u
cd "$HOME/workspace/pfe-radar" || exit 1
KEY="$HOME/workspace/oracle-vps/amine-azure-01_key.pem"
PROXY="python3 $HOME/workspace/oracle-vps/proxy_connect.py %h %p"
VM="azureuser@68.210.144.14"

ssh -N -L 15432:127.0.0.1:5432 -o ConnectTimeout=20 \
  -o StrictHostKeyChecking=accept-new -o ProxyCommand="$PROXY" \
  -o ExitOnForwardFailure=yes -i "$KEY" "$VM" &
TUNNEL_PID=$!
sleep 5

DBURL=$(ssh -o ConnectTimeout=20 -o StrictHostKeyChecking=accept-new \
  -o ProxyCommand="$PROXY" -i "$KEY" "$VM" \
  "grep DATABASE_URL ~/pfe-radar/.env" 2>/dev/null \
  | cut -d= -f2- | sed 's/@127.0.0.1:5432/@127.0.0.1:15432/')

if [ -z "$DBURL" ]; then
  echo "ERROR: could not read the remote DATABASE_URL"
  kill "$TUNNEL_PID" 2>/dev/null
  exit 1
fi

DATABASE_URL="$DBURL" .venv/bin/python -m app.collect_pfedaba
RC=$?
kill "$TUNNEL_PID" 2>/dev/null

echo "--- public health after collection ---"
curl -s --max-time 15 http://68.210.144.14:8000/health
echo
exit $RC
