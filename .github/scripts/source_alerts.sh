#!/bin/bash
# One GitHub issue per source that returned "0 jobs (check layout)" in the last 3 finished
# runs (job-agent source-alerts). Later runs comment on it; it closes once the source finds
# jobs again. GitHub emails the repo owner on each. Usage: source_alerts.sh <alerts.json>
set -euo pipefail
ALERTS="$1"
LABEL=source-alert
PREFIX="Source returns 0 jobs: "
RUN_URL="${GITHUB_SERVER_URL}/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}"
gh label create "$LABEL" --color d93f0b --description "A job source keeps returning 0 jobs" \
  --force >/dev/null
open_issues=$(gh issue list --label "$LABEL" --state open --limit 200 --json number,title)

issue_for() {  # number of the open issue for source $1, or empty
  jq -r --arg t "$PREFIX$1" '.[] | select(.title == $t) | .number' <<<"$open_issues" | head -1
}

jq -r '.broken[]' "$ALERTS" | while IFS= read -r src; do
  n=$(issue_for "$src")
  if [ -n "$n" ]; then
    gh issue comment "$n" --body "Still 0 jobs in run $RUN_URL." >/dev/null
    echo "commented #$n: $src"
  else
    gh issue create --label "$LABEL" --title "$PREFIX$src" --body "\`$src\` returned 0 jobs \
(the note \`$src: 0 jobs (check layout)\`) in each of the last 3 finished daily runs, latest: \
$RUN_URL.

The page was read but nothing parsed, which usually means the site changed its layout, the \
search URL went stale, or the board is empty. Fix the parser or the entry in \`companies.yaml\` / \
\`searches.yaml\`, or turn the source off. This issue closes itself once the source finds jobs again."
    echo "opened: $src"
  fi
done

jq -r '.[].title' <<<"$open_issues" | while IFS= read -r title; do
  src="${title#"$PREFIX"}"
  [ "$src" = "$title" ] && continue
  if ! jq -e --arg s "$src" '.zero_latest | index($s)' "$ALERTS" >/dev/null; then
    n=$(issue_for "$src")
    gh issue close "$n" --comment "Found jobs again in run $RUN_URL." >/dev/null
    echo "closed #$n: $src"
  fi
done
