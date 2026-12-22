#!/usr/bin/env bash
# Set up monitoring on the Proxmox host. Run as root from a copy of this directory: bash install.sh [remove]
# Leaves the Proxmox firewall and the VMs alone.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPT_DIR=/opt/homelab-oob
UNIT_DIR=/etc/systemd/system
DROPIN_DIR=$UNIT_DIR/prometheus-node-exporter.service.d
METRICS=/var/lib/prometheus/node-exporter/pve.prom

fail() { echo "STOPPED: $*" >&2; exit 1; }

install_monitoring() {
    # The drop-in goes first: Debian starts the exporter during the install.
    install -D -m 644 "$HERE/node-exporter.conf" "$DROPIN_DIR/homelab.conf"
    apt-get update
    apt-get install -y --no-install-recommends prometheus-node-exporter
    install -D -m 644 "$HERE/pve-metrics.py" "$SCRIPT_DIR/pve-metrics.py"
    install -m 644 "$HERE"/pve-metrics.{service,timer} "$UNIT_DIR"
    systemctl daemon-reload
    systemctl restart prometheus-node-exporter
    systemctl enable --now pve-metrics.timer
    systemctl start pve-metrics.service
    systemctl is-active --quiet prometheus-node-exporter || fail "the exporter isn't running"
    ! grep '^pve_check_success.* 0$' "$METRICS" || fail "the checks above failed, see: journalctl -u pve-metrics"
    cat "$METRICS"
    echo "Installed. Check from the Wyse: curl http://192.168.69.71:9100/metrics"
}

remove_monitoring() {
    systemctl disable --now pve-metrics.timer
    apt-get purge -y prometheus-node-exporter
    rm -rf "$DROPIN_DIR"
    rm -f "$UNIT_DIR"/pve-metrics.{service,timer} "$SCRIPT_DIR/pve-metrics.py" "$METRICS"
    systemctl daemon-reload
    echo "Removed."
}

[[ $EUID -eq 0 ]] || fail "run it as root"
case ${1:-install} in
    install) install_monitoring ;;
    remove) remove_monitoring ;;
    *) fail "use: install or remove" ;;
esac
