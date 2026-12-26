#!/usr/bin/env bash
# Send Proxmox's own warnings and errors to ntfy instead of email, which can't leave home (port 25 is blocked).
# Run as root on the Proxmox host, with the ntfy topic on stdin: bash notify.sh [remove]
set -euo pipefail

NOTIFICATIONS=/cluster/notifications
TARGET=ntfy
MATCHER=problems-to-ntfy
SEVERITIES=warning,error,unknown  # "unknown" is mail from system tools, such as SMART warnings

fail() { echo "STOPPED: $*" >&2; exit 1; }
encode() { printf '%s' "$1" | base64 -w0; }
exists() { pvesh get "$NOTIFICATIONS/$1" --output-format json > /dev/null 2>&1; }

remove_ntfy() {
    pvesh set "$NOTIFICATIONS/matchers/default-matcher" --disable 0
    ! exists "matchers/$MATCHER" || pvesh delete "$NOTIFICATIONS/matchers/$MATCHER"
    ! exists "endpoints/webhook/$TARGET" || pvesh delete "$NOTIFICATIONS/endpoints/webhook/$TARGET"
}

send_to_ntfy() {
    local topic
    read -r topic
    [[ $topic =~ ^[A-Za-z0-9_-]+$ ]] || fail "that isn't an ntfy topic"
    remove_ntfy
    pvesh create "$NOTIFICATIONS/endpoints/webhook" --name "$TARGET" --method post \
        --url 'https://ntfy.sh/{{ secrets.topic }}' \
        --header "name=Title,value=$(encode 'optiplex: {{ title }}')" \
        --body "$(encode '{{ message }}')" \
        --secret "name=topic,value=$(encode "$topic")"
    pvesh create "$NOTIFICATIONS/targets/$TARGET/test"
    pvesh create "$NOTIFICATIONS/matchers" --name "$MATCHER" --target "$TARGET" --match-severity "$SEVERITIES"
    pvesh set "$NOTIFICATIONS/matchers/default-matcher" --disable 1
    echo "Proxmox now reports problems to ntfy. A test message is on its way."
}

[[ $EUID -eq 0 ]] || fail "run it as root"
case ${1:-install} in
    install) send_to_ntfy ;;
    remove) remove_ntfy ;;
    *) fail "use: install or remove" ;;
esac
