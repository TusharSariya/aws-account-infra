#!/usr/bin/env bash
# Run a deploy unit: an ID in deploy-units.json, or the folder of a Terragrunt unit.
# Usage: ./scripts/infra.sh <unit-id or folder> <tofu-subcommand> [arguments...]
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $# -lt 2 ]]; then
  echo "usage: $0 <unit-id> <tofu-subcommand> [arguments...]" >&2
  exit 2
fi

UNIT_ID="$1"; shift
SUBCOMMAND="$1"; shift
TOOL=(tofu)
VAR_FILE=""
if [[ "$UNIT_ID" == live/* && -f "$REPO_ROOT/$UNIT_ID/terragrunt.hcl" ]]; then
  UNIT_ID="${UNIT_ID%/}"
  UNIT_PATH="$UNIT_ID"
  TOOL=("${TERRAGRUNT_BIN:-$REPO_ROOT/scripts/terragrunt.py}")
  export AWS_PROFILE="${AWS_PROFILE:-admin}"
else
  UNIT_JSON="$(python3 "$REPO_ROOT/scripts/deploy-units.py" get "$UNIT_ID")"
  read -r UNIT_PATH VAR_FILE CLOUD < <(python3 -c 'import json,sys; u=json.load(sys.stdin); print(u["path"], u["var_file"], u["cloud"])' <<<"$UNIT_JSON")

  if [[ "$CLOUD" == "aws" ]]; then
    export AWS_PROFILE="${AWS_PROFILE:-admin}"
  fi
fi

case "$SUBCOMMAND" in
  plan | apply | destroy | refresh | import | console)
    # A Terragrunt unit passes its own.
    set -- "$SUBCOMMAND" ${VAR_FILE:+-var-file="$REPO_ROOT/$VAR_FILE"} "$@"
    ;;
  *)
    set -- "$SUBCOMMAND" "$@"
    ;;
esac

# Anything that changes state takes the apply lock first, in the name of a pull
# request. See docs/runbooks/apply-lock.md.
# The arguments now start with the subcommand, so $2 is `rm` in `state rm`.
case "$SUBCOMMAND ${2:-}" in
  "state list" | "state show" | "state pull") CHANGES=false ;;
  "workspace list" | "workspace show" | "workspace select") CHANGES=false ;;
  apply\ * | destroy\ * | import\ * | refresh\ * | taint\ * | untaint\ * | state\ * | workspace\ *) CHANGES=true ;;
  *) CHANGES=false ;;
esac
if [[ "$CHANGES" == true ]]; then
  if [[ ! "${APPLY_PR:-}" =~ ^[1-9][0-9]*$ ]]; then
    echo "error: '$SUBCOMMAND' takes the apply lock. Set APPLY_PR to the number of the open pull request being applied:" >&2
    echo "  APPLY_PR=123 $0 $UNIT_ID $SUBCOMMAND" >&2
    exit 2
  fi
  AWS_PROFILE="${AWS_PROFILE:-admin}" python3 "$REPO_ROOT/scripts/apply_lock.py" take \
    --pr "$APPLY_PR" --sha "$(git -C "$REPO_ROOT" rev-parse HEAD)" "$UNIT_ID"
fi

cd "$REPO_ROOT/$UNIT_PATH"
exec "${TOOL[@]}" "$@"
