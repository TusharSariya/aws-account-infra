#!/usr/bin/env bash
# Only install or restore the reviewed launcher. Never start or stop a guest here.
set -euo pipefail
umask 077
[[ $EUID -eq 0 && $# -eq 1 ]]
base=/usr/local/lib/main-control-plane
current="$base/launch.sh"
backup="$base/launch-before-3vcpu.sh"
state=/var/lib/main-control-plane
[[ -f $state/source-fenced && -f $state/copy-verified ]]
original=da02703251010476ceae001ef5e411e28ab94a6a86b795a8fb89b01709d46d93
tmp=$(mktemp "$base/.launch.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
case "$1" in
  install)
    candidate=$(dirname -- "$0")/launch.sh
    if [[ ! -e $backup ]]; then
      echo "$original  $current" | sha256sum --check --status
      install -m 0700 "$current" "$backup"
    fi
    echo "$original  $backup" | sha256sum --check --status
    if ! cmp -s "$current" "$backup"; then
      sed 's/-smp 2 -m 5120 /-smp 3 -m 5632 /' "$backup" | cmp - "$current"
    fi
    sed 's/-smp 2 -m 5120 /-smp 3 -m 5376 /' "$backup" > "$tmp"
    cmp "$tmp" "$candidate"
    grep -q -- '-smp 3 -m 5376 ' "$tmp"
    ;;
  rollback)
    echo "$original  $backup" | sha256sum --check --status
    sed 's/-smp 2 -m 5120 /-smp 3 -m 5376 /' "$backup" | cmp - "$current"
    cat "$backup" > "$tmp"
    ;;
  *) exit 2 ;;
esac
bash -n "$tmp"
chmod 0755 "$tmp"
mv -T "$tmp" "$current"
sha256sum "$current"
echo 'Launcher installed. Running VM unchanged.'
