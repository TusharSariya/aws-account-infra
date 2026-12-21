#!/usr/bin/env bash
# Stage only. Guest shutdown/activation is a separate, checkpointed operation.
set -euo pipefail
umask 077
[[ $EUID -eq 0 && $# -eq 1 ]]
base=/usr/local/lib/main-control-plane
current="$base/launch.sh"
backup="$base/launch-before-monitoring.sh"
state=/var/lib/main-control-plane
[[ -f $state/source-fenced && -f $state/copy-verified ]]
original=17b8bef7e5e502fa7d1df701db732a160ec212f65b61a8f464041ea1a676e618
portal=fe227bd3f982e50bcbe8185c020ad7ea83161bf5856ce3da9d9878b7df61436c
candidate=6b9a6ac198746c7c8887f3026999ba7121e075aa1e0f2bd6ddc3af08d59244e4
check() { echo "$1  $2" | sha256sum --check --status; }
tmp=$(mktemp "$base/.launch.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
case "$1" in
  install)
    # Initial monitoring adoption must still boot at its reviewed baseline.
    # The separate portal trial requires a fresh backup and host memory check.
    source_launcher="$(dirname -- "$0")/launch.sh"
    check "$portal" "$source_launcher"
    sed 's/-smp 3 -m 6144 /-smp 3 -m 5632 /' "$source_launcher" > "$tmp"
    check "$candidate" "$tmp"
    if check "$original" "$current"; then
      if [[ ! -e $backup ]]; then install -m 0700 "$current" "$backup"; fi
    else
      check "$candidate" "$current"
    fi
    check "$original" "$backup"
    systemctl is-enabled --quiet ssh.service
    systemctl is-enabled --quiet NetworkManager.service
    systemctl is-enabled --quiet main-control-plane.service
    for svc in ssh NetworkManager main-control-plane main-control-plane-network; do
      systemctl is-active --quiet "$svc"
    done
    profile=$(nmcli -g GENERAL.CONNECTION device show wlp5s0b1)
    [[ -n "$profile" && -z $(nmcli -g connection.permissions connection show "$profile") ]]
    [[ $(nmcli -g connection.autoconnect connection show "$profile") == yes ]]
    [[ $(nmcli -g 802-11-wireless-security.psk-flags connection show "$profile") == 0 ]]
    [[ $(systemctl is-enabled suspend.target || true) == masked ]]
    [[ $(systemctl get-default) =~ ^(graphical|multi-user)\.target$ ]]
    # Never stop an unlocked or busy graphical session.
    sessions=$(loginctl list-sessions --no-legend --no-pager | awk '{print $1}')
    for s in $sessions; do
      case $(loginctl show-session "$s" -p Type --value) in
        x11|wayland)
          [[ $(loginctl show-session "$s" -p Class --value) == greeter ]] && continue
          [[ $(loginctl show-session "$s" -p LockedHint --value) == yes ]]
          [[ $(loginctl show-session "$s" -p IdleHint --value) == yes ]]
          ;;
      esac
    done
    disk=$state/vm/monitoring.qcow2
    if [[ ! -e $disk ]]; then
      # 18 GiB provisioned plus 12 GiB of space outside the new image.
      [[ $(df --output=avail -B1 "$state/vm" | tail -1) -ge $((30 * 1024**3)) ]]
      # The unprivileged child owns its temporary file and expands $f.
      # shellcheck disable=SC2016
      runuser -u tushar -- bash -eu -c '
        cd /var/lib/main-control-plane/vm
        umask 077
        f=$(mktemp .metrics-XXXXXXXX)
        qemu-img create -f qcow2 "$f" 18G
        ln "$f" monitoring.qcow2
        rm -- "$f"
      '
    fi
    [[ -f "$disk" && ! -L "$disk" ]]
    runuser -u tushar -- qemu-img info --force-share --output=json "$disk" |
      python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d["format"]=="qcow2" and d["virtual-size"]==18*1024**3 and not d.get("backing-filename") else 1)'
    systemctl set-default multi-user.target
    systemctl stop display-manager.service
    for svc in ssh NetworkManager main-control-plane main-control-plane-network; do
      systemctl is-active --quiet "$svc"
    done
    awk '/^MemAvailable:/ {ok=($2>=786432)} END {exit !ok}' /proc/meminfo
    ;;
  rollback)
    # Before disk adoption only. Leave the disk itself and all data intact.
    check "$candidate" "$current"
    check "$original" "$backup"
    cat "$backup" > "$tmp"
    ;;
  reduce-memory)
    check "$candidate" "$current"
    sed 's/-smp 3 -m 5632 /-smp 3 -m 5376 /' "$current" > "$tmp"
    ;;
  *) exit 2 ;;
esac
bash -n "$tmp"
chmod 0755 "$tmp"
mv -T "$tmp" "$current"
sha256sum "$current"
echo 'Launcher installed. Running VM unchanged.'
