#!/usr/bin/env bash
# Runs a fleet command inside the cluster:  k8s/fleet.sh verify <run>
# A pod of its own, because there may be no worker to exec into: they scale to zero.
set -euo pipefail
pod="fleet-cli-$RANDOM$RANDOM"
k() { kubectl --namespace fleet "$@"; }
trap 'k delete pod "$pod" --ignore-not-found --wait=false >/dev/null' EXIT

k run "$pod" --image=scraping-fleet:local --restart=Never --env=FLEET_REDIS_URL=redis://redis:6379/0 \
  -- python -m fleet "$@" >/dev/null
for _ in $(seq 120); do
  phase=$(k get pod "$pod" -o jsonpath='{.status.phase}')
  case $phase in
    Succeeded | Failed)
      k logs "$pod"
      [ "$phase" = Succeeded ]
      exit
      ;;
  esac
  sleep 0.5
done
echo "$pod did not finish in 60 s" >&2
exit 1
