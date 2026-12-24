#!/usr/bin/env bash
# Put an issue on the "Homelab and Apps" project and set its status and priority.
# usage: scripts/issue-board.sh <issue> <Backlog|Ready|"In progress"|Blocked|Done> <Now|Next|Later>
set -euo pipefail

if [[ $# -ne 3 ]]; then
  sed -n '3s/^# //p' "$0" >&2
  exit 2
fi
issue=$1 status=$2 priority=$3
owner=TusharSariya repo=aws-account-infra number=2

fields=$(gh project field-list "$number" --owner "$owner" --format json --limit 50)
# Prints "<field id> <option id>", or fails when the name is not an option.
lookup() {
  jq -er --arg f "$1" --arg o "$2" \
    '.fields[] | select(.name == $f) | .id as $id | .options[] | select(.name == $o) | "\($id) \(.id)"' \
    <<<"$fields" || { echo "Unknown $1: $2" >&2; exit 2; }
}
status_ids=$(lookup Status "$status")
priority_ids=$(lookup Priority "$priority")

project=$(gh project view "$number" --owner "$owner" --format json --jq .id)
item=$(gh project item-add "$number" --owner "$owner" \
  --url "https://github.com/$owner/$repo/issues/$issue" --format json --jq .id)
for ids in "$status_ids" "$priority_ids"; do
  gh project item-edit --project-id "$project" --id "$item" \
    --field-id "${ids% *}" --single-select-option-id "${ids#* }" >/dev/null
done
echo "#$issue: $status, $priority"
