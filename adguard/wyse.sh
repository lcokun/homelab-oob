#!/usr/bin/env bash
# Set up AdGuard Home on the Wyse. Run from a copy of this repo: sudo bash adguard/wyse.sh <command>
#   install   download, configure, start and check it; run again after changing VERSION to update it
#   remove    undo all of it, including the settings and the query log
# Needs the monitoring from monitoring/wyse.sh, whose probes do the checking.
# No device uses it until its address is set as the nameserver in the Tailscale admin console.
set -euo pipefail

VERSION=v1.0.3
SHA256=a0c599480f511178abec1fe1c05a7a7656a9772611618f1968243bd62ccabd2e
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PROGRAM_DIR=/usr/local/lib/adguardhome
STATE_DIR=/var/lib/adguardhome
CONFIG=$STATE_DIR/AdGuardHome.yaml
UNIT=/etc/systemd/system/adguardhome.service
SERVICE_USER=adguardhome
BLACKBOX=http://127.0.0.1:9115/probe
WEB_PORT=3000
MIN_PASSWORD_LENGTH=12
STARTUP_TRIES=45

fail() { echo "STOPPED: $*" >&2; exit 1; }

# The Wyse must not depend on its own DNS server: if that broke, alerts and `ws` would go with it.
keep_wyse_off_tailnet_dns() {
    tailscale set --accept-dns=false
    for ((try = 0; try < 10; try++)); do
        getent ahostsv4 ntfy.sh > /dev/null && return
        sleep 1
    done
    tailscale set --accept-dns=true
    fail "the Wyse can't look up names without Tailscale's DNS, so that is back on"
}

install_program() (  # a subshell, so the cleanup runs as soon as it ends
    local download
    download=$(mktemp -d)
    trap 'rm -rf "$download"' EXIT
    curl -fsSL -o "$download/adguard.tar.gz" \
        "https://github.com/AdguardTeam/AdGuardHome/releases/download/$VERSION/AdGuardHome_linux_amd64.tar.gz"
    echo "$SHA256  $download/adguard.tar.gz" | sha256sum --check --quiet || fail "the download doesn't match its checksum"
    tar -xzf "$download/adguard.tar.gz" -C "$download" --no-same-owner
    install -D -m 755 "$download/AdGuardHome/AdGuardHome" "$PROGRAM_DIR/AdGuardHome"
)

ask_password_hash() {
    local password again
    read -rsp "New password for the AdGuard page (user mel): " password; echo >&2
    read -rsp "Again: " again; echo >&2
    [[ $password == "$again" ]] || fail "the passwords differ"
    ((${#password} >= MIN_PASSWORD_LENGTH)) || fail "use at least $MIN_PASSWORD_LENGTH characters"
    printf '%s' "$password" | perl -e '
        local $/; my $password = <STDIN>;
        open my $random, "<", "/dev/urandom" or die; read $random, my $bytes, 21;
        my @letters = (".", "/", "A".."Z", "a".."z", 0..9);
        print crypt($password, q($2b$10$) . join("", map { $letters[ord($_) & 63] } split //, $bytes) . ".");'
}

install_config() {
    local hash
    hash=$(ask_password_hash)
    [[ $hash =~ ^\$2b\$10\$.{53}$ ]] || fail "couldn't hash the password"
    install -d -m 700 -o "$SERVICE_USER" -g "$SERVICE_USER" "$STATE_DIR"
    sed -e "s|@PASSWORD_HASH@|$hash|" -e "s|@TAILSCALE_IP@|$TAILSCALE_IP|" "$REPO/adguard/AdGuardHome.yaml" |
        install -m 600 -o "$SERVICE_USER" -g "$SERVICE_USER" /dev/stdin "$CONFIG"
}

probe() {  # blackbox module, DNS server
    curl -sf "$BLACKBOX?module=$1&target=$2" | grep -x 'probe_success 1' > /dev/null
}

wait_for_probe() {  # blackbox module, DNS server, what a failure means
    for ((try = 0; try < STARTUP_TRIES; try++)); do
        ! probe "$1" "$2" || return 0
        sleep 1
    done
    journalctl -u adguardhome -n 15 --no-pager -o cat >&2
    fail "$3"
}

check_running() {
    for address in 127.0.0.1 "$TAILSCALE_IP"; do
        wait_for_probe dns "$address" "AdGuard doesn't answer on $address"
        wait_for_probe dns_blocked "$address" "AdGuard on $address doesn't block a known ad domain"
    done
    # tailscaled holds the web port on the tailnet address once it's shared.
    if ss -Htuln "sport = :53 or sport = :$WEB_PORT" | awk '{print $5}' |
        grep -v -e '^127\.0\.0\.1:' -e "^${TAILSCALE_IP//./\\.}:" -e '%tailscale0:'; then
        fail "the addresses above are open to the room network"
    fi
    for service in room-watchdog ws-remote; do
        systemctl is-active --quiet "$service" || fail "$service isn't running"
    done
}

install_adguard() {
    curl -sf "$BLACKBOX?module=dns_blocked&target=127.0.0.1" > /dev/null ||
        fail "the monitoring doesn't know AdGuard yet, run monitoring/wyse.sh install first"
    [[ -e $CONFIG || -z $(ss -Htuln 'sport = :53') ]] || fail "something else already uses port 53"
    keep_wyse_off_tailnet_dns
    install_program
    id "$SERVICE_USER" > /dev/null 2>&1 || useradd --system --home-dir "$STATE_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
    [[ -e $CONFIG ]] || install_config
    install -m 644 "$REPO/adguard/adguardhome.service" "$UNIT"
    systemctl daemon-reload
    systemctl enable adguardhome
    systemctl restart adguardhome
    check_running
    tailscale serve --bg --http="$WEB_PORT" "127.0.0.1:$WEB_PORT"
    echo "AdGuard is running and blocking. No device uses it yet."
}

remove_adguard() {
    local answer
    echo "Devices lose DNS if the Tailscale admin console still lists the Wyse as a nameserver."
    read -rp "Type 'removed' if it no longer does: " answer
    [[ $answer == removed ]] || fail "take the nameserver out first"
    tailscale serve --http="$WEB_PORT" off || echo "Tailscale wasn't sharing port $WEB_PORT"
    systemctl disable --now adguardhome
    rm -rf "$UNIT" "$PROGRAM_DIR" "$STATE_DIR"
    systemctl daemon-reload
    userdel "$SERVICE_USER"
    echo "Removed. The Wyse itself still ignores Tailscale's DNS, which is harmless."
}

[[ $EUID -eq 0 ]] || fail "run it with sudo"
TAILSCALE_IP=$(tailscale ip -4)
case ${1:-} in
    install) install_adguard ;;
    remove) remove_adguard ;;
    *) fail "use: install or remove" ;;
esac
