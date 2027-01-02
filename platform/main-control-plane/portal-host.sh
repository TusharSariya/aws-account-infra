#!/usr/bin/env bash
# Run on the headless laptop only. Never restart the guest from this helper.
set -euo pipefail
[[ $EUID == 0 && $(hostname) == tushar-Studio-1458 ]]
[[ $(systemctl get-default) == multi-user.target ]]
for svc in ssh NetworkManager main-control-plane main-control-plane-network; do
  systemctl is-active --quiet "$svc"
done
base=/usr/local/lib/main-control-plane
current=$base/launch.sh
backup=$base/launch-before-portal.sh
digest=6b9a6ac198746c7c8887f3026999ba7121e075aa1e0f2bd6ddc3af08d59244e4
units=(cups-browsed.service cups.path cups.socket cups.service ModemManager.service)
state=/var/lib/main-control-plane/portal-services
check() { echo "$digest  $1" | sha256sum --check --status; }
case "${1:-}" in
  headless)
    [[ ! -e $state ]]
    [[ $(LC_ALL=C lpstat -r) == "scheduler is running" ]]
    jobs=$(lpstat -o)
    printers=$(lpstat -v 2>&1 || true)
    modems=$(mmcli -L)
    profiles=$(nmcli -t -f TYPE connection show)
    [[ -z $jobs && $printers == "lpstat: No destinations added." ]]
    [[ $modems == "No modems were found" ]]
    ! grep -Eq '^(gsm|cdma)$' <<<"$profiles" || exit 1
    for unit in "${units[@]}"; do
      [[ $(systemctl is-enabled "$unit") == enabled ]]
    done
    touch "$state"
    systemctl mask --now "${units[@]}"
    ;;
  restore-services)
    [[ -f $state ]]
    systemctl unmask "${units[@]}"
    systemctl enable --now "${units[@]}"
    unlink "$state"
    ;;
  stage|rollback)
    # Keep the verified baseline. Only stage one of the reviewed sizes.
    if [[ $1 == rollback ]]; then
      size=5632
      [[ -f $backup ]]
    else
      case "${2:-}" in 5760|5888|6144) size=$2 ;; *) exit 2 ;; esac
    fi
    [[ -f /var/lib/main-control-plane/source-fenced && -f /var/lib/main-control-plane/copy-verified ]]
    if [[ ! -e $backup ]]; then
      check "$current"
      install -m 0700 "$current" "$backup"
    fi
    check "$backup"
    old=$(sed -nE 's/.*-smp 3 -m ([0-9]+) .*/\1/p' "$current")
    case "$old" in 5632|5760|5888|6144) ;; *) exit 1 ;; esac
    sed "s/-smp 3 -m 5632 /-smp 3 -m $old /" "$backup" | cmp - "$current"
    [[ $1 == rollback ]] || awk -v extra="$((size-old))" '/^MemAvailable:/ {ok=($2 >= (512+extra)*1024)} END {exit !ok}' /proc/meminfo
    tmp=$(mktemp "$base/.portal.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    sed "s/-smp 3 -m 5632 /-smp 3 -m $size /" "$backup" >"$tmp"
    bash -n "$tmp"
    chmod 0755 "$tmp"
    mv -T "$tmp" "$current"
    ;;
  *) exit 2 ;;
esac
