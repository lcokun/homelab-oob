#!/usr/bin/env bash
# Set up monitoring on the Wyse. Run from a copy of this repo: sudo bash monitoring/wyse.sh <command>
#   install     packages, configs and checks; starts everything except Prometheus, so nothing can alert yet
#   test-alert  send one made-up alert to the phone; its "resolved" follows within about 20 minutes
#   start       ask for the healthchecks.io URL, then start Prometheus and with it the real alerts
#   remove      undo all of it, including the recorded history
set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
CONFIG_DIR=/etc/prometheus/homelab
SECRETS_DIR=$CONFIG_DIR/secrets
HEALTHCHECKS_URL_FILE=$SECRETS_DIR/healthchecks_url
WATCHDOG_ENV=/etc/homelab-oob/room-watchdog.env
SCRIPT_DIR=/opt/homelab-oob
UNIT_DIR=/etc/systemd/system
POLICY=/usr/sbin/policy-rc.d
SERVICES=(prometheus prometheus-alertmanager prometheus-node-exporter prometheus-blackbox-exporter)
SMART_TIMER=prometheus-node-exporter-smartmon.timer
UNUSED_TIMERS=(prometheus-node-exporter-{apt,ipmitool-sensor,mellanox-hca-temp,nvme}.timer)
LOCAL_PORTS='909[0-9]|9100|9115'
STARTUP_TRIES=30

fail() { echo "STOPPED: $*" >&2; exit 1; }

install_packages() {
    # Debian starts services as soon as they're installed, open to the network. This holds them back.
    [[ ! -e $POLICY ]] || fail "$POLICY already exists, look at it first"
    trap 'rm -f "$POLICY"' EXIT
    printf '#!/bin/sh\nexit 101\n' > "$POLICY"
    chmod 755 "$POLICY"
    apt-get update
    apt-get install -y --no-install-recommends "${SERVICES[@]}" prometheus-node-exporter-collectors smartmontools
    rm -f "$POLICY"
    trap - EXIT
    systemctl disable --now "${UNUSED_TIMERS[@]}"
}

install_files() {
    install -d -m 755 "$CONFIG_DIR"
    install -d -m 750 -g prometheus "$SECRETS_DIR"
    install -m 644 "$REPO"/monitoring/{prometheus,alertmanager,blackbox,alerts,alerts.test}.yml "$CONFIG_DIR"
    install -m 644 "$REPO/wyse/bmc-metrics.py" "$SCRIPT_DIR"
    install -m 644 "$REPO"/wyse/bmc-metrics.{service,timer} "$REPO/monitoring/monitoring.slice" "$UNIT_DIR"
    for service in "${SERVICES[@]}"; do
        install -D -m 644 "$REPO/monitoring/dropins/$service.conf" "$UNIT_DIR/$service.service.d/homelab.conf"
    done
}

save_secret() {  # path, value on stdin
    install -m 640 -g prometheus /dev/stdin "$1"
}

save_ntfy_url() {
    local topic
    topic=$(sed -n 's/^ALERT_TOPIC=//p' "$WATCHDOG_ENV")
    [[ $topic =~ ^[A-Za-z0-9_-]+$ ]] || fail "no usable ALERT_TOPIC in $WATCHDOG_ENV"
    printf 'https://ntfy.sh/%s' "$topic" | save_secret "$SECRETS_DIR/ntfy_url"
}

check_configs() {
    promtool check config "$CONFIG_DIR/prometheus.yml"
    (cd "$CONFIG_DIR" && promtool test rules alerts.test.yml)
    amtool check-config "$CONFIG_DIR/alertmanager.yml"
    prometheus-blackbox-exporter --config.check --config.file="$CONFIG_DIR/blackbox.yml"
}

wait_for() {  # url
    for ((try = 0; try < STARTUP_TRIES; try++)); do
        curl -sf -o /dev/null "$1" && return
        sleep 1
    done
    fail "$1 doesn't answer"
}

require_metric() {  # url, line pattern, what it means
    curl -sf "$1" | grep -E "$2" > /dev/null || fail "$3"
}

check_running() {
    wait_for http://127.0.0.1:9100/metrics
    wait_for http://127.0.0.1:9115/metrics
    wait_for http://127.0.0.1:9093/-/ready
    local node=http://127.0.0.1:9100/metrics
    require_metric "$node" '^node_filesystem_avail_bytes.*mountpoint="/"' "no disk readings"
    require_metric "$node" '^node_systemd_unit_state.*room-watchdog.*state="active".* 1$' "room-watchdog isn't seen as running"
    require_metric "$node" '^smartmon_device_smart_healthy' "no SSD health reading"
    require_metric "$node" '^bmc_last_success_timestamp_seconds' "no BMC reading"
    require_metric 'http://127.0.0.1:9115/probe?module=ping&target=192.168.69.1' '^probe_success 1$' "can't ping the router"
    require_metric 'http://127.0.0.1:9115/probe?module=dns&target=1.1.1.1' '^probe_success 1$' "the DNS probe fails"
    require_metric 'http://127.0.0.1:9115/probe?module=ntfy_health&target=https://ntfy.sh/v1/health' '^probe_success 1$' "the ntfy probe fails"
    # tailscaled holds 9090 on the tailnet address once `start` has shared it.
    if ss -Htlnp | grep -v '"tailscaled"' | awk '{print $4}' | grep -E ":($LOCAL_PORTS)\$" | grep -v '^127\.0\.0\.1:'; then
        fail "the ports above are open to the network"
    fi
    for service in room-watchdog ws-remote; do
        systemctl is-active --quiet "$service" || fail "$service isn't running"
    done
}

install_monitoring() {
    local prometheus_was_running=no
    ! systemctl is-active --quiet prometheus || prometheus_was_running=yes
    install_packages
    install_files
    save_ntfy_url
    check_configs
    systemctl daemon-reload
    systemctl enable prometheus-{alertmanager,node-exporter,blackbox-exporter} "$SMART_TIMER" bmc-metrics.timer
    systemctl restart prometheus-{alertmanager,node-exporter,blackbox-exporter} "$SMART_TIMER" bmc-metrics.timer
    systemctl start "${SMART_TIMER%.timer}.service" bmc-metrics.service
    check_running
    if [[ $prometheus_was_running == yes ]]; then
        systemctl restart prometheus
        echo "Updated. Prometheus restarted with the new config."
    else
        systemctl disable prometheus
        echo "Installed and checked. Real alerts are still off. Next: test-alert"
    fi
}

send_test_alert() {
    amtool --alertmanager.url=http://127.0.0.1:9093 alert add TestAlert host=wyse severity=warning \
        --annotation=summary="Test alert, nothing is wrong"
    echo "Sent. It should reach the phone in about a minute, and its \"resolved\" within about 20."
}

ask_healthchecks_url() {
    local url
    read -rp "Ping URL of the new healthchecks.io check: " url
    [[ $url =~ ^https://hc-ping\.com/[0-9a-f-]{36}$ ]] || fail "that doesn't look like https://hc-ping.com/<uuid>"
    ! grep -qF "$url" "$WATCHDOG_ENV" || fail "that's the room watchdog's check, make a second one"
    printf '%s' "$url" | save_secret "$HEALTHCHECKS_URL_FILE"
}

start_alerts() {
    [[ -s $HEALTHCHECKS_URL_FILE ]] || ask_healthchecks_url
    systemctl enable --now prometheus
    wait_for http://127.0.0.1:9090/-/ready
    tailscale serve --bg --http=9090 127.0.0.1:9090
    echo "Real alerts are on."
}

remove_monitoring() {
    tailscale serve --http=9090 off || echo "Tailscale wasn't sharing port 9090"
    systemctl disable --now bmc-metrics.timer
    apt-get purge -y "${SERVICES[@]}" prometheus-node-exporter-collectors
    rm -rf "$CONFIG_DIR" /var/lib/homelab-oob/metrics
    for service in "${SERVICES[@]}"; do rm -rf "$UNIT_DIR/$service.service.d"; done
    rm -f "$UNIT_DIR"/bmc-metrics.{service,timer} "$UNIT_DIR/monitoring.slice" "$SCRIPT_DIR/bmc-metrics.py"
    systemctl daemon-reload
    echo "Removed. room-watchdog and ws-remote were not touched."
}

[[ $EUID -eq 0 ]] || fail "run it with sudo"
case ${1:-} in
    install) install_monitoring ;;
    test-alert) send_test_alert ;;
    start) start_alerts ;;
    remove) remove_monitoring ;;
    *) fail "use: install, test-alert, start or remove" ;;
esac
