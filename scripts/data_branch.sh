#!/usr/bin/env bash
# The history of the daily collection, kept on the `data` branch, checked out in data/.
#   data_branch.sh fetch             data/ with the branch, or empty if it does not exist yet
#   data_branch.sh save <page.md>    commits fleet.db and the page as README.md, and pushes
#   data_branch.sh keep <file>...    commits fleet.db and these files, as they are, and pushes
set -euo pipefail

case "$1" in
fetch)
  url="https://x-access-token:${GH_TOKEN:-}@github.com/${GITHUB_REPOSITORY:-}"
  url="${DATA_REMOTE:-$url}"
  # 2 = the branch does not exist. Any other failure must stop here: starting an empty history
  # because the network failed would collect everything again.
  code=0
  git ls-remote --exit-code --heads "$url" data >/dev/null || code=$?
  case "$code" in
  0) git clone -q --depth 1 --branch data "$url" data ;;
  2)
    git init -q -b data data
    git -C data remote add origin "$url"
    ;;
  *)
    echo "could not read the data branch (git ls-remote: $code)" >&2
    exit 1
    ;;
  esac
  ;;
save)
  {
    echo "# Daily collection"
    echo
    echo "The gazette of the municipalities of Pernambuco (AMUPE), collected every day by the"
    echo "[Daily collection](https://github.com/${GITHUB_REPOSITORY}/actions/workflows/daily.yml) workflow."
    echo "A day is only \`ok\` when the totals the site announces, the articles listed, the articles read"
    echo "and the codes in the day's PDF editions are the same. Weekends usually end as \`confirmed_empty\`:"
    echo "every entity answered that it has no article. \`fleet.db\` (SQLite) has the full verdict of every run."
    echo
    echo "The open solicitations of North Carolina are collected after it: [ncevp.md](ncevp.md) says what"
    echo "opened, closed or changed between the last two runs proven complete."
    echo
    cat "$2"
  } >data/README.md
  files=(README.md)
  ;&
keep)
  if [ "$1" = keep ]; then
    shift
    cp "$@" data/
    files=()
    for f in "$@"; do files+=("$(basename "$f")"); done
  fi
  cd data
  git config user.name "github-actions[bot]"
  git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
  git add "${files[@]}" fleet.db
  # The day left halfway, if there is one; gone from the branch once it is over.
  if [ -e halfway.json ] || git ls-files --error-unmatch halfway.json >/dev/null 2>&1; then
    git add -A halfway.json
  fi
  if git diff --cached --quiet; then
    echo "nothing new to save"
    exit 0
  fi
  git commit -q -m "Collection of $(date -u +%Y-%m-%d)"
  git push -q origin data
  ;;
*)
  echo "usage: data_branch.sh fetch | save <page.md> | keep <file>..." >&2
  exit 2
  ;;
esac
