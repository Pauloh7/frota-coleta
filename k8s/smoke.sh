#!/usr/bin/env bash
# Proves the autoscaling on the current cluster: from zero workers, seeds a run, and requires
# more than one worker at some point, an `ok` verdict and zero workers again at the end.
set -euo pipefail
cd "$(dirname "$0")"
replicas() { kubectl --namespace fleet get deployment worker -o jsonpath='{.status.replicas}'; }
start=$SECONDS peak=0 finished=""
say() { printf '%4ds  %s\n' $((SECONDS - start)) "$*"; }

# With nothing to do, KEDA takes the first worker down.
wait_for_zero() {
  for _ in $(seq 90); do
    n=$(replicas)
    if [ "${n:-0}" = 0 ]; then return; fi
    sleep 2
  done
  say "still ${n} workers"
  return 1
}

wait_for_zero
run=$(./fleet.sh seed notices http://target:8001/notices | tail -1)
start=$SECONDS
say "seeded $run with 0 workers"

last=0
for _ in $(seq 240); do
  n=$(replicas)
  n=${n:-0}
  if [ "$n" != "$last" ]; then say "$n workers"; fi
  last=$n
  if [ "$n" -gt "$peak" ]; then peak=$n; fi
  open=$(kubectl --namespace fleet exec redis-0 -- redis-cli scard "fleet:run:$run:open")
  if [ "$open" = 0 ]; then
    finished=yes
    break
  fi
  sleep 1
done
say "open tasks: $open; most workers at once: $peak"
./fleet.sh verify "$run"
[ -n "$finished" ] && [ "$peak" -gt 1 ]
wait_for_zero
say "back to 0 workers"
