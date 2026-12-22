#!/usr/bin/env bash
# One issue that says the daily collection needs a look: open while it does, closed when it is over.
#   daily_issue.sh result <name>=<result>...   the results of the jobs of a run
#   daily_issue.sh overdue <hours>             has a scheduled run started in the last <hours>?
# Needs GH_TOKEN, GITHUB_REPOSITORY and RUN_URL.
set -euo pipefail

LABEL="daily-collection"
export GH_REPO="$GITHUB_REPOSITORY"

current() { gh issue list --state open --label "$LABEL" --limit 1 --json number --jq '.[0].number // empty'; }

report() {
  local number
  number="$(current)"
  if [ -n "$number" ]; then
    gh issue comment "$number" --body "$1"
  else
    gh label create "$LABEL" --color B60205 --description "The daily collection needs a look" --force
    gh issue create --title "The daily collection needs a look" --label "$LABEL" --body "$1"
  fi
}

case "${1:-}" in
result)
  shift
  [ $# -gt 0 ] || { echo "result: no job given" >&2; exit 2; }
  all_good=yes text=""
  for job in "$@"; do
    [ "${job##*=}" = success ] || all_good=no
    text+="${job%=*}: **${job##*=}**. "
  done
  if [ "$all_good" = yes ]; then
    number="$(current)"
    if [ -n "$number" ]; then
      gh issue close "$number" --comment "Every collection ended with a good verdict: $RUN_URL"
    fi
  else
    report "${text}The verdicts are in the summary of the run: $RUN_URL"
  fi
  ;;
overdue)
  since="$(date -u -d "$2 hours ago" +%Y-%m-%dT%H:%M:%SZ)"
  # If GitHub does not answer, this stops here, red: no answer is not "no run".
  runs="$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/daily.yml/runs?event=schedule&branch=main&per_page=1&created=%3E%3D$since" --jq .total_count)"
  if ! [[ "$runs" =~ ^[0-9]+$ ]]; then
    echo "GitHub did not say how many runs there were: '$runs'" >&2
    exit 1
  fi
  echo "$runs scheduled run(s) since $since"
  if [ "$runs" -eq 0 ]; then
    report "No scheduled daily collection started in the last $2 hours. Checked by $RUN_URL"
  fi
  ;;
*)
  echo "usage: daily_issue.sh result <name>=<result>... | overdue <hours>" >&2
  exit 2
  ;;
esac
